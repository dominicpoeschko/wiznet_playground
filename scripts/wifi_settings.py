#!/usr/bin/env python3
"""The radio's two networks for a board: from a credentials file into its settings flash (WifiSettings.hpp).

    ./scripts/wifi_settings.py provision --wifi-credentials FILE HOST    # over the admin port: `wifi sta`, `wifi ap`
    ./scripts/wifi_settings.py hex --wifi-credentials FILE --out PATH    # the settings cell as an Intel hex
    ./scripts/wifi_settings.py region --wifi-credentials FILE --out PATH # the same two sectors as raw bytes
    ./scripts/wifi_settings.py check --wifi-credentials FILE             # is the file usable (says what is set)
    ./scripts/wifi_settings.py --self-test

The credentials never enter the source or the build: the firmware takes them at run time and keeps them in two flash
sectors of their own. A board that is on a network gets them with `provision` (devcheck.sh, run_all.sh and net_test.py
do it with --wifi-credentials). A board without one - every radio board after the change that moved them out of the
build, and any whose settings sectors were erased - cannot be reached on the admin port: flash the `hex` output
through its probe once (docs/TESTING.md "WiFi credentials"); a reflash of the image keeps the sectors.

THE FILE: mode 600 (anything readable by group or others is refused), KEY=value lines, one a value - the value is
everything after the first '=' up to the end of the line, taken as it is (no quotes, no escapes); blank lines and
lines starting with '#' are skipped, any other line is refused.

    WIZNET_WIFI_SSID=<the network the radio joins as a station>
    WIZNET_WIFI_PASSPHRASE=<its passphrase; empty or left out: an open network>
    WIZNET_AP_SSID=<the network the radio serves as an access point>
    WIZNET_AP_PASSPHRASE=<its passphrase: required, an open access point is refused>

A role whose SSID is missing is left out. Nothing here prints a value, its length or its hex: what is set is said as
"set" / "not set", and an error names the field. The output files are written mode 600 and hold the values in the
clear (a flash cell is no secret store): delete them after the flash.
"""

import argparse
import os
import re
import stat
import struct
import sys
import tempfile
import zlib

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

# The cell (Kvasir_SDK src/kvasir/Runtime/CellStore.hpp): +0 magic 'KCEL', +4 sequence, +8 length, +12 CRC-32/ISO-HDLC
# over bytes 0..11 and the payload, +16 the payload; a cell is 16 + 196 bytes rounded up to the 256-byte page.
CELL_MAGIC = 0x4C45434B
HEADER_BYTES = 16
PAGE_BYTES = 256
SECTOR_BYTES = 4096
# kvasir_devices' Cyw43StoredNetworks.hpp, which src/services/WifiSettings.hpp takes the cell from: flashOffset,
# flashSectors, StoredNetwork's layout. The self-test reads them out of it.
FLASH_OFFSET = 0x1FB000
FLASH_SECTORS = 2
XIP_BASE = 0x10000000
SSID_BYTES = 32
PASSPHRASE_BYTES = 64
NETWORK_BYTES = SSID_BYTES + PASSPHRASE_BYTES + 2
STORED_BYTES = 2 * NETWORK_BYTES

KEYS = {
    "WIZNET_WIFI_SSID": ("station", "ssid"),
    "WIZNET_WIFI_PASSPHRASE": ("station", "passphrase"),
    "WIZNET_AP_SSID": ("ap", "ssid"),
    "WIZNET_AP_PASSPHRASE": ("ap", "passphrase"),
}
KEY_LINE = re.compile(r'^([A-Z0-9_]+)=(.*)$')


class CredentialsError(Exception):
    """The file cannot be used. The message names a field or the file, never a value."""


def check_network(role, ssid, passphrase):
    """The firmware's checkStation / checkAccessPoint (WifiSettings.hpp), on octets. None or the reason (no value)."""
    if not ssid:
        return f"{role}: SSID is empty"
    if len(ssid) > SSID_BYTES:
        return f"{role}: SSID exceeds {SSID_BYTES} octets"
    if len(passphrase) > PASSPHRASE_BYTES:
        return f"{role}: passphrase exceeds {PASSPHRASE_BYTES} characters"
    if role == "ap" and not passphrase:
        return "ap: an access point needs a passphrase: an open one is not served"
    if passphrase and len(passphrase) < 8:
        return f"{role}: passphrase is under 8 characters"
    return None


def read_credentials(path):
    """{"station": (ssid, passphrase) or None, "ap": ...} as bytes, from a mode-600 file. Raises CredentialsError."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError as e:
        raise CredentialsError(
            f"{path}: cannot open it ({e.strerror})") from None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise CredentialsError(f"{path}: not a regular file")
        if st.st_mode & 0o077:
            raise CredentialsError(f"{path}: mode {stat.S_IMODE(st.st_mode):o} - group or others can read it; "
                                   f"chmod 600 it")
        if st.st_uid != os.getuid():
            raise CredentialsError(f"{path}: not owned by this user")
        with os.fdopen(fd, "rb") as f:
            fd = None
            raw = f.read()
    finally:
        if fd is not None:
            os.close(fd)
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        # not the codec's message: it names the octet and where it is
        raise CredentialsError(f"{path}: not UTF-8") from None
    found = {"station": {}, "ap": {}}
    for number, line in enumerate(text.splitlines(), start=1):
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        m = KEY_LINE.match(line)
        if not m:
            # the line number only: the line may be a value
            raise CredentialsError(f"{path}: line {number} is not KEY=value")
        if m.group(1) in KEYS:
            role, field = KEYS[m.group(1)]
            found[role][field] = m.group(2).encode("utf-8")
    out = {}
    for role, fields in found.items():
        ssid = fields.get("ssid", b"")
        passphrase = fields.get("passphrase", b"")
        if not ssid:
            if passphrase:
                raise CredentialsError(
                    f"{path}: {role}: a passphrase without an SSID")
            out[role] = None
            continue
        why = check_network(role, ssid, passphrase)
        if why:
            raise CredentialsError(f"{path}: {why}")
        out[role] = (ssid, passphrase)
    if out["station"] is None and out["ap"] is None:
        raise CredentialsError(
            f"{path}: no network in it (WIZNET_WIFI_SSID=... or WIZNET_AP_SSID=...)")
    return out


def describe(creds):
    """What is set, never what it is."""
    def one(role, label):
        net = creds[role]
        if net is None:
            return f"{label} not set"
        return f"{label} set" + (", open" if not net[1] else ", with a passphrase")
    return f"{one('station', 'station')}; {one('ap', 'access point')}"


def _network(net):
    ssid, passphrase = net if net is not None else (b"", b"")
    return (ssid.ljust(SSID_BYTES, b"\0") + passphrase.ljust(PASSPHRASE_BYTES, b"\0")
            + bytes([len(ssid), len(passphrase)]))


def payload(creds):
    """WifiSettings::Stored's bytes."""
    data = _network(creds["station"]) + _network(creds["ap"])
    assert len(data) == STORED_BYTES
    return data


def cell(data, sequence=1):
    """One CellStore cell holding `data`: a page, the rest 0xFF."""
    head = struct.pack("<III", CELL_MAGIC, sequence, len(data))
    crc = zlib.crc32(head + data) & 0xFFFFFFFF
    raw = head + struct.pack("<I", crc) + data
    size = -(-len(raw) // PAGE_BYTES) * PAGE_BYTES
    return raw + b"\xff" * (size - len(raw))


def region(creds):
    """The store's two sectors: the cell first, everything else erased - no older cell is left to win."""
    data = cell(payload(creds))
    return data + b"\xff" * (FLASH_SECTORS * SECTOR_BYTES - len(data))


def _record(kind, address, data):
    body = bytes([len(data), (address >> 8) & 0xFF,
                 address & 0xFF, kind]) + data
    return ":" + (body + bytes([(-sum(body)) & 0xFF])).hex().upper()


def intel_hex(data, base):
    """`data` at `base` (an XIP address) as Intel hex, every byte - the erased ones too, so a flash erases and
    writes the whole region."""
    lines = []
    high = None
    for at in range(0, len(data), 16):
        address = base + at
        if address >> 16 != high:
            high = address >> 16
            lines.append(_record(4, 0, high.to_bytes(2, "big")))
        lines.append(_record(0, address & 0xFFFF, data[at:at + 16]))
    lines.append(":00000001FF")
    return "\n".join(lines) + "\n"


def access_point(path):
    """(ssid, passphrase) of the file's access point as text, or None and why - for a suite that joins the device's
    own access point (net_ap.py, net_dhcp_client.py). The why names no value."""
    if not path:
        return None, "no --wifi-credentials file"
    try:
        net = read_credentials(path)["ap"]
    except CredentialsError as e:
        return None, str(e)
    if net is None:
        return None, f"{path}: no access point in it"
    return (net[0].decode("utf-8"), net[1].decode("utf-8")), ""


def write_private(path, data):
    """`data` into `path`, mode 600 from its first byte (never readable by anybody else meanwhile)."""
    directory = os.path.dirname(os.path.abspath(path))
    fd, tmp = tempfile.mkstemp(dir=directory, prefix=".wifi_settings.")
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.replace(tmp, path)
    except BaseException:
        os.unlink(tmp)
        raise


def commands(creds):
    """(label, admin line) for each network that is set. The label is what may be printed."""
    out = []
    for role, word in (("station", "sta"), ("ap", "ap")):
        net = creds[role]
        if net is None:
            continue
        line = f"wifi {word} {net[0].hex()}"
        if net[1]:
            line += f" {net[1].hex()}"
        out.append((f"wifi {word}", line))
    return out


def provision(host, path, log=print, port=None):
    """Send the file's networks to the device on `host`. True when every one was stored. Prints what happened,
    never a value: a reply of the firmware names none either, and a failure here prints the reply, not the line."""
    import devlib  # noqa: PLC0415 - the admin client, only for this
    port = port or devlib.ADMIN_PORT
    try:
        creds = read_credentials(path)
    except CredentialsError as e:
        log(f"wifi credentials: {e}")
        return False
    status = devlib.parse(devlib.admin(host, "status", port=port) or "")
    if not status:
        log(f"wifi credentials: {host} did not answer `status`")
        return False
    if "wifi_" not in status.get("build", ""):
        log(
            f"wifi credentials: not a radio build ({status.get('build', '?')}): nothing to store")
        return True
    log(f"wifi credentials: {describe(creds)}")
    ok = True
    for label, line in commands(creds):
        try:
            reply = devlib.admin_strict(host, line, port=port)
        except (OSError, devlib.ReplyCut) as e:
            log(f"{label}: no answer from {host} ({type(e).__name__})")
            ok = False
            continue
        first = (reply.splitlines() or [""])[0]
        if not first.startswith(f"stored {label.split()[1]}"):
            ok = False
        log(f"{label}: {first}")
    return ok


def _self_test(cell_header):
    failures = []

    def expect(ok, what):
        if not ok:
            failures.append(what)

    # the numbers against the header they come from
    with open(cell_header, encoding="utf-8") as f:
        header = f.read()
    expect(re.search(r"flashOffset\s*=\s*0x1F'B000U", header)
           and FLASH_OFFSET == 0x1FB000, "flashOffset")
    expect(re.search(r"flashSectors\s*=\s*2;", header)
           and FLASH_SECTORS == 2, "flashSectors")
    expect(re.search(r"std::array<char, 32>\s+ssid", header)
           and SSID_BYTES == 32, "ssid size")
    expect(re.search(r"std::array<char, 64>\s+passphrase", header)
           and PASSPHRASE_BYTES == 64, "passphrase size")
    expect(f"sizeof(StoredNetworks) == {STORED_BYTES}" in header,
           "sizeof(StoredNetworks)")

    with tempfile.TemporaryDirectory() as d:
        good = os.path.join(d, "good.conf")
        write_private(good, b'# the bench\nWIZNET_WIFI_SSID=a "b" c\nWIZNET_WIFI_PASSPHRASE=\n\n'
                            b'WIZNET_AP_SSID=ap\nWIZNET_AP_PASSPHRASE=1234=5678\nOTHER=x\n')
        expect(os.stat(good).st_mode & 0o777 ==
               0o600, "write_private makes mode 600")
        creds = read_credentials(good)
        expect(creds == {"station": (b'a "b" c', b""), "ap": (
            b"ap", b"1234=5678")}, "the KEY=value lines parse, a value taken as it is")
        expect(describe(
            creds) == "station set, open; access point set, with a passphrase", "describe")
        expect(commands(creds) == [("wifi sta", "wifi sta 61202262222063"),
                                   ("wifi ap", "wifi ap 6170 313233343d35363738")], "the admin lines")

        def refused(content, mode=0o600, needle=""):
            p = os.path.join(d, "bad.conf")
            with open(p, "wb") as f:
                f.write(content)
            os.chmod(p, mode)
            try:
                read_credentials(p)
            except CredentialsError as e:
                return needle in str(e) and "secret" not in str(e)
            return False

        expect(refused(b'WIZNET_WIFI_SSID=n\nWIZNET_WIFI_PASSPHRASE=secret12\n', 0o644, "chmod 600"),
               "a file others can read is refused")
        expect(refused(b'WIZNET_AP_SSID=n\n',
               needle="needs a passphrase"), "an open access point refused")
        expect(refused(b'WIZNET_WIFI_SSID=n\nWIZNET_WIFI_PASSPHRASE=secret\n', needle="under 8"),
               "a short passphrase refused, the value not named")
        expect(refused(b'WIZNET_WIFI_SSID=' + b"n" * 33 + b'\n',
               needle="exceeds 32"), "33 octets refused")
        expect(refused(b'WIZNET_WIFI_PASSPHRASE=secret12\n', needle="without an SSID"),
               "a passphrase without an SSID refused")
        expect(refused(b"# nothing\n", needle="no network"),
               "an empty file refused")
        expect(refused(b'WIZNET_WIFI_SSID=n\nsecret12\n', needle="line 2 is not KEY=value"),
               "a line that is not KEY=value refused, the line not named")
        expect(refused(b'WIZNET_WIFI_SSID=n\nWIZNET_WIFI_PASSPHRASE=secret12\xff\n',
                       needle="not UTF-8"),
               "a file that is not UTF-8 refused, the octet not named")

    # provision against a made-up admin port: the lines it sends, and nothing it prints names a value
    import socket  # noqa: PLC0415
    import threading  # noqa: PLC0415

    import devlib  # noqa: PLC0415
    # the made-up port asks for none, whatever this machine's build tree sets
    devlib.ADMIN_TOKEN = ""
    secret = b"provision-secret"
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "creds.conf")
        write_private(
            path, b'WIZNET_WIFI_SSID=home\nWIZNET_WIFI_PASSPHRASE=' + secret + b'\n')
        server = socket.create_server(("127.0.0.1", 0))
        seen = []

        def answer(build, reply):
            for _ in range(2):
                conn, _ = server.accept()
                with conn:
                    line = conn.makefile("rb").readline().decode().strip()
                    seen.append(line)
                    conn.sendall(
                        (f"build {build}\n" if line == "status" else reply).encode() + b"end\n")
                    if build != "wifi_x":
                        return

        for build, reply, want in (("wifi_x", "stored sta, joining\n", True),
                                   ("wifi_x", "refused: SSID is empty\n", False),
                                   ("release_log", "", True)):
            seen.clear()
            said = []
            t = threading.Thread(target=answer, args=(build, reply))
            t.start()
            got = provision("127.0.0.1", path, said.append,
                            port=server.getsockname()[1])
            t.join(5)
            expect(got is want,
                   f"provision on {build} answering {reply.strip()!r}")
            expect(not any(secret.decode() in x or secret.hex() in x or "home" in x for x in said),
                   "provision prints no value")
            if build == "wifi_x":
                expect(seen == [
                       "status", f"wifi sta {b'home'.hex()} {secret.hex()}"], "provision's lines")
            else:
                expect(seen == ["status"] and any(
                    "not a radio build" in x for x in said), "a wired board is left")
        server.close()

    # the cell: CellStore's layout and CRC
    data = payload(creds)
    c = cell(data)
    magic, seq, length, crc = struct.unpack_from("<IIII", c)
    expect(len(c) == PAGE_BYTES and magic == CELL_MAGIC and seq ==
           1 and length == STORED_BYTES, "the cell's header")
    expect(crc == zlib.crc32(
        c[:12] + data), "the cell's CRC over the header's 12 bytes and the payload")
    expect(c[HEADER_BYTES + STORED_BYTES:] == b"\xff" *
           (PAGE_BYTES - HEADER_BYTES - STORED_BYTES), "padding 0xFF")
    expect(data[SSID_BYTES + PASSPHRASE_BYTES:NETWORK_BYTES]
           == bytes([7, 0]), "the station's lengths")
    r = region(creds)
    expect(len(r) == 8192 and r[PAGE_BYTES:] == b"\xff" *
           (8192 - PAGE_BYTES), "the region: one cell, the rest erased")
    text = intel_hex(r, XIP_BASE + FLASH_OFFSET)
    lines = text.splitlines()
    expect(lines[0] == ":02000004101FCB" and lines[-1] ==
           ":00000001FF", "the hex's address and end records")
    expect(all((sum(bytes.fromhex(line[1:])) & 0xFF) ==
           0 for line in lines), "every record's checksum")
    expect(sum(int(line[1:3], 16) for line in lines if line[7:9]
           == "00") == 8192, "every byte of the region")

    for f in failures:
        print(f"wifi_settings: FAILED {f}")
    print(f"wifi_settings: {'FAILED' if failures else 'ok'} (self-test)")
    return 1 if failures else 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--self-test", action="store_true")
    parser.add_argument("--kvasir-devices", metavar="DIR", default=os.path.join(HERE, "..", "..", "kvasir_devices"),
                        help="--self-test: the checkout whose cell this is held against (default: next to this one)")
    sub = parser.add_subparsers(dest="cmd")
    for name in ("provision", "hex", "region", "check"):
        p = sub.add_parser(name)
        p.add_argument("--wifi-credentials", required=True,
                       metavar="FILE", help="mode 600, KEY=value lines")
        if name == "provision":
            p.add_argument("host")
        if name in ("hex", "region"):
            p.add_argument("--out", required=True,
                           help="written mode 600; delete it after the flash")
    args = parser.parse_args(argv)
    if args.self_test:
        return _self_test(os.path.join(args.kvasir_devices, "src", "kvasir", "Net", "drivers", "Cyw43",
                                       "Cyw43StoredNetworks.hpp"))
    if args.cmd is None:
        parser.error("a command, or --self-test")
    if args.cmd == "provision":
        return 0 if provision(args.host, args.wifi_credentials) else 1
    try:
        creds = read_credentials(args.wifi_credentials)
    except CredentialsError as e:
        print(f"wifi credentials: {e}", file=sys.stderr)
        return 2
    if args.cmd == "check":
        print(f"{args.wifi_credentials}: {describe(creds)}")
        return 0
    data = region(creds)
    if args.cmd == "hex":
        write_private(args.out, intel_hex(
            data, XIP_BASE + FLASH_OFFSET).encode())
        where = f"flash 0x{FLASH_OFFSET:06X}..0x{FLASH_OFFSET + len(data) - 1:06X}"
    else:
        write_private(args.out, data)
        where = f"{len(data)} bytes"
    print(f"{args.out}: {describe(creds)} ({where}, mode 600 - delete it after use)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
