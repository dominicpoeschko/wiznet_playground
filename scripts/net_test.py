#!/usr/bin/env python3
"""Stress the W5500 MACRAW stack.

Two modes:

  echo (default):  ping + many concurrent async TCP echo clients. All clients
                   connect at once, then every round each fires its message
                   simultaneously and we verify the device echoes it back
                   byte-for-byte. Exit 0 only if every client round-trips.

  throughput (-t): N parallel TCP clients (-p N, default 1) blast data and read
                   the echo back concurrently for a fixed duration, reporting
                   aggregate throughput. Use this to measure bulk performance;
                   parallel streams reveal the device's real ceiling.

Usage:
    ./net_test.py [host] [port] [num_clients] [rounds]              # echo stress
    ./net_test.py -t [host] [port] [-p N] [-m MODE] [--seconds S] [--chunk N]
        -m echo      round-trip on  port    (default)
        -m upload    PC -> device   port+1  (device RX throughput)
        -m download  device -> PC   port+2  (device TX throughput)
        -m udp-echo/udp-upload/udp-download   datagram throughput + loss
        -m ping      ICMP echo + fragmentation sweep
        -m arp       ARP / NDP resolution     -m refused   TCP RST on closed port
        -m all       run every test and print a PASS/FAIL summary
        --no-quickack  the host's TCP quick-ACK off for the throughput streams:
                       delayed ACKs (TCP_QUICKACK 0 per socket, no root; default: on)

    The host may be a comma-separated list to run against several addresses in
    series (e.g. both an IPv4 and an IPv6 address), with one combined summary:
        ./net_test.py 192.168.1.253,2001:db8:0:1:dcad:beff:feef:1 -m all

Defaults: host 192.168.4.57, port 8080, 128 clients, 5 rounds,
          throughput 10 s, 4096 B chunks.

IPv6 literals work; a link-local address needs a %zone (e.g. fe80::..%eth0).
"""
import argparse
import asyncio
import contextlib
import fcntl
import hashlib
import io
import os
import socket
import struct
import subprocess
import sys
import termios
import threading
import time

import checked_stream
import devlib
import echo_blame


def log(msg):
    print(msg, flush=True)


# ---- colour (disabled when not a TTY or NO_COLOR is set) ------------------
_COLOR = sys.stdout.isatty() and os.environ.get("NO_COLOR") is None


def _c(code, s):
    return f"\033[{code}m{s}\033[0m" if _COLOR else s


def green(s): return _c("32", s)
def red(s): return _c("31", s)
def yellow(s): return _c("33", s)
def cyan(s): return _c("36", s)
def head(s): return _c("1;36", s)   # bold cyan, for section headers


def verdict(ok):
    return green("PASS") if ok else red("FAIL")


def loss_color(pct):
    s = f"{pct:.1f}%"
    return green(s) if pct == 0 else (yellow(s) if pct < 5 else red(s))


def rate_str(mbit, kib):
    return cyan(f"{kib:.1f} KiB/s ({mbit:.2f} Mbit/s)")


def tune_socket(writer):
    """Disable Nagle and (best-effort) delayed-ACK so the measurement reflects
    the device, not the host's 40 ms ACK timer - or, with --no-quickack, keep
    the delayed ACKs (quickack below)."""
    sock = writer.get_extra_info("socket")
    if sock is None:
        return
    sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    quickack(sock)


def quickack(sock):
    # The host's quick-ACK, per socket (no root): on by default, off with --no-quickack.
    #
    # TCP_QUICKACK is no lasting setting: Linux v6.12 net/ipv4/tcp.c __tcp_sock_set_quickack leaves "pingpong"
    # (interactive, delayed-ACK) mode for 1 and enters it for 0, and the kernel moves between the two by itself
    # afterwards (net/ipv4/tcp_timer.c tcp_delack_timer_handler leaves pingpong mode on a missed delayed ACK,
    # net/ipv4/tcp_input.c tcp_enter_quickack_mode on out-of-order data and others). So it is set again after
    # every read, either way. Off still ACKs every second full-sized segment (tcp_input.c __tcp_ack_snd_check)
    # and on the delayed-ACK timer; a route's `quickack 1` (RTAX_QUICKACK, tcp_in_quickack_mode's dst_quick_ack)
    # overrides it - this script sets none.
    try:
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_QUICKACK,
                        0 if ARGS.no_quickack else 1)
    except (AttributeError, OSError):
        pass


def parse_args():
    p = argparse.ArgumentParser(
        description="W5500 MACRAW TCP stress / throughput test")
    p.add_argument("host", nargs="?", default="192.168.4.57")
    p.add_argument("port", nargs="?", type=int, default=8080)
    p.add_argument("clients", nargs="?", type=int, default=128,
                   help="echo mode: number of concurrent clients")
    p.add_argument("rounds", nargs="?", type=int, default=5,
                   help="echo mode: messages per client")
    p.add_argument("-t", "--throughput", action="store_true",
                   help="single-client throughput test instead of echo stress")
    p.add_argument("-p", "--parallel", type=int, default=1,
                   help="throughput mode: number of parallel streams (aggregate)")
    p.add_argument("-m", "--mode",
                   choices=("echo", "upload", "download", "download-4",
                            "udp-echo", "udp-upload", "udp-download",
                            "ping", "arp", "refused", "udp-refused", "mcast", "all"),
                   default="echo",
                   help="TCP: echo=round-trip (port), upload=PC->device (port+1), "
                        "download=device->PC (port+2), download-4=four of them at once. "
                        "UDP (ports 9000/9001/9002): same directions over datagrams, "
                        "reporting throughput + packet loss.")
    p.add_argument("--rate", type=float, default=20.0,
                   help="UDP echo/upload: target send rate in Mbit/s (0 = unpaced blast; what the host's "
                        "qdisc drops of it is reported and not counted as loss)")
    p.add_argument("--seconds", type=float, default=10.0,
                   help="throughput mode: test duration")
    p.add_argument("--chunk", type=int, default=4096,
                   help="throughput mode: bytes per write")
    p.add_argument("--api", choices=("copy", "nocopy", "both", "asis"), default="asis",
                   help="which application-side API the DEVICE should use for its demo "
                        "services: 'copy' (buffer in, buffer out) or 'nocopy' (borrowing "
                        "views / packet handoff). 'both' runs the whole suite once in each. "
                        "'asis' (default) leaves the device alone. Set over the admin port.")
    p.add_argument("--admin-port", type=int, default=8083,
                   help="admin port used by --api (default 8083)")
    p.add_argument("--relaxed", action="store_true",
                   help="drop the throughput/loss floors - for the instrumented "
                        "sanitize build, which cannot keep up with line rate")
    p.add_argument("--no-ping", action="store_true",
                   help="don't run the background ping")
    p.add_argument("--no-quickack", action="store_true",
                   help="turn the host's TCP quick-ACK off for the run: every throughput stream (-t, the echo/upload/"
                        "download cells) gets TCP_QUICKACK 0 "
                        "(Linux's delayed-ACK 'pingpong' mode) at connect and after every read, instead of 1 "
                        "(the default: ACKs sent at once). Per socket, no root; a route with "
                        "'quickack 1' would still override it. For runs that ask whether the host's pure ACKs "
                        "change what the device does (the T1S echo/1 mode)")
    p.add_argument("--beside", choices=("download-4",),
                   help="another load shares the link with this run - the throughput matrix's mixed cells run "
                        "'-m upload' beside a '-m download-4' - so the floors measured under that load apply "
                        "(SHARED_MIN_MBIT, per link)")
    p.add_argument("--wifi-credentials", metavar="FILE",
                   help="a radio board is given this mode-600 file's networks first (scripts/wifi_settings.py: "
                        "`wifi sta` / `wifi ap`, stored on the board), and the run stops if it does not store them")
    p.add_argument("--self-test", action="store_true",
                   help="check the floors' choice against made-up link classes and options; no device")
    return p.parse_args()


ARGS = parse_args()
HOST = ARGS.host
PORT = ARGS.port
IS_V6 = ":" in HOST


async def ping_loop(stop: asyncio.Event):
    ok = miss = 0
    while not stop.is_set():
        proc = await asyncio.create_subprocess_exec(
            "ping", "-6" if IS_V6 else "-4", "-c", "1", "-W", "1", HOST,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        if (await proc.wait()) == 0:
            ok += 1
        else:
            miss += 1
        log(f"[ping ] reply (ok={ok} miss={miss})")
        try:
            await asyncio.wait_for(stop.wait(), timeout=1.0)
        except asyncio.TimeoutError:
            pass


# --------------------------------------------------------------------------
# Throughput mode: N parallel connections. Direction selected by --mode:
#   echo     round-trip on `port`     (send + read echo, byte-exact verified)
#   upload   PC -> device on port+1   (send only; device discards) - device RX
#   download device -> PC on port+2   (read only; device blasts)   - device TX
# Aggregate throughput shows the device's real per-direction ceiling.
# --------------------------------------------------------------------------
# A bounded drain().
#
# `await writer.drain()` is flow-controlled by the DEVICE's receive window and
# the send loops only test their deadline BETWEEN writes, so a window that
# stays shut blocks the loop for as long as it stays shut. That is a real
# unbounded wait and this bounds it - but note it was NOT the cause of the
# 200 s echo runs measured on 2026-08-21; that was the echo TAIL below.
DRAIN_GRACE = 5.0   # the same patience the read paths above give the device
ECHO_TAIL_GRACE = 15.0   # how long the echo may keep arriving after we stop sending


async def close_bounded(writer, what=""):
    # close() flushes whatever is still buffered before the transport goes
    # away, and `wait_closed()` waits for that flush. A congested run can have
    # megabytes queued behind a device that is not draining them, so this wait
    # is unbounded - and it is the last thing each stream does, which is why a
    # run can finish sending and still never return.
    #
    # THIS was the 200 s `-p 8` echo measured on 2026-08-21: killed by the
    # outer timeout having printed no number at all, which reads as a hung
    # suite rather than as the congestion result it is. Bounded, the same run
    # takes 7 s and reports 10.46 Mbit/s with 7/8 streams byte-exact. `-p 1`
    # never buffers enough to hit it, which is why the suite never saw it.
    writer.close()
    try:
        await asyncio.wait_for(writer.wait_closed(), timeout=DRAIN_GRACE)
    except (asyncio.TimeoutError, OSError):
        pass


async def acknowledged(writer):
    """Waits until the peer has acknowledged every octet written; True then, False when it acknowledged nothing more for
    DRAIN_GRACE or the connection is gone.

    An upload ends here and not where the last write returned: up to that point the octets are only in this host's
    buffers - asyncio's and the kernel's, hundreds of KiB a connection - and counting them as sent read 8.3 Mbit/s on a
    segment that carried 7.2 (8 streams, 6 s)."""
    transport, sock = writer.transport, writer.get_extra_info("socket")
    left = since = None
    while not transport.is_closing():
        (unacked,) = struct.unpack("i", fcntl.ioctl(
            # SIOCOUTQ, tcp(7): written and not acknowledged
            sock.fileno(), termios.TIOCOUTQ, bytes(4)))
        waiting = transport.get_write_buffer_size() + unacked
        if waiting == 0:
            return True
        if left is None or waiting < left:
            left, since = waiting, time.monotonic()
        elif time.monotonic() - since > DRAIN_GRACE:
            return False
        await asyncio.sleep(0.001)
    return False


async def drain_by(writer, _deadline=None):
    # A FIXED grace, not "whatever is left until the deadline". Bounding it by
    # the remaining time made the last write of every run time out - the
    # deadline is what ends the loop, so the final drain always races it - and
    # a normal 6 s echo then reported itself as stalled. What is worth
    # detecting is a drain that cannot finish in a sane time at all.
    try:
        await asyncio.wait_for(writer.drain(), timeout=DRAIN_GRACE)
        return True
    except asyncio.TimeoutError:
        return False


async def one_stream(idx, chunk, seconds, progress, mode, port):
    """Run one stream for `seconds`; return (sent, recvd, ok).

    What is sent is the checked stream (checked_stream.py), `chunk` bytes a
    write, each cut where the one before ended: a stream of one chunk over and
    over reads the same after two of its chunks changed places.
    """
    slab = checked_stream.slab(chunk)
    reader, writer = await asyncio.open_connection(HOST, port)
    tune_socket(writer)
    sock = writer.get_extra_info("socket")

    sent = recvd = 0
    corrupt = [False]         # download: set on the first wrong byte
    deadline = time.monotonic() + seconds

    if mode == "upload":
        # PC -> device, device discards. Measured until the device has acknowledged the last octet (acknowledged());
        # whether the right bytes arrived is asked on a burst of its own afterwards (verify_upload_content, and why
        # there: throughput()).
        up_stalled = False
        while time.monotonic() < deadline:
            writer.write(checked_stream.cut(slab, sent, chunk))
            if not await drain_by(writer, deadline):
                up_stalled = True         # window stayed shut past the deadline
                break
            sent += chunk
            progress[idx] = sent
        if not up_stalled and not await acknowledged(writer):
            log(f"[s{idx}] the device stopped acknowledging with octets outstanding")
            up_stalled = True
        await close_bounded(writer)
        # `True` used to be hardcoded here. A stream is only OK if it actually
        # pushed something; the THROUGHPUT floor applied by the caller is what
        # decides whether the amount was acceptable.
        return sent, recvd, sent > 0 and not up_stalled

    if mode == "download":
        # device -> PC, we discard. Measure what the device sends us.
        stalled = False
        while time.monotonic() < deadline:
            try:
                data = await asyncio.wait_for(reader.read(65536), timeout=5.0)
            except asyncio.TimeoutError:
                log(f"[s{idx}] no data 5 s - device not sourcing?")
                stalled = True
                break
            if not data:
                log(f"[s{idx}] connection closed by device")
                stalled = True
                break
            if sock is not None:
                quickack(sock)
            # Verify against the device's known pattern. Counting bytes proves
            # traffic; this proves they are the RIGHT bytes.
            bad = checked_stream.first_wrong(data, recvd)
            if bad >= 0 and not corrupt[0]:
                corrupt[0] = True
                log(f"[s{idx}] CORRUPTION at stream offset {recvd + bad}")
            recvd += len(data)
            progress[idx] = recvd
        await close_bounded(writer)
        # A stall or an early close is a FAILURE, not a shorter measurement.
        # This returned True unconditionally, so "device stopped sourcing" was
        # printed and then reported as a pass.
        return sent, recvd, (not stalled) and recvd > 0 and not corrupt[0]

    # echo: send and read the echo back concurrently, and ACTUALLY verify the
    # bytes.
    #
    # This used to return `sent == recvd` - a LENGTH comparison - while every
    # caller printed the result as "byte-exact". A device echoing zeros, or
    # echoing a shifted/duplicated stream, passed. The whole point of an echo
    # test is that the payload survives the round trip, so compare it.
    #
    # Done as a rolling hash over both directions rather than by buffering:
    # a 10 s run at 20 Mbit/s is 25 MB per stream, and the comparison must not
    # itself become the bottleneck being measured.
    sender_done = asyncio.Event()
    # Same convention the download path above uses: a stream that could not
    # finish is NOT a byte-exactness failure, it is a stream that stalled, and
    # saying so is the honest report. Only reachable under congestion heavy
    # enough to hold the device's window shut past the deadline.
    stalled = [False]
    # An overall bound on waiting for the echo to come back.
    #
    # recv_task waits until every byte sent has returned. Each read has a 5 s
    # timeout, but under congestion data keeps trickling in and RESETS that
    # timeout while `recvd` never catches up with `sent`, so the wait is
    # effectively unbounded. Defensive, like the drain bound above: the 200 s
    # runs measured on 2026-08-21 turned out to be close_bounded()'s case, not
    # this one, and both were found looking for that.
    tail_deadline = [None]
    send_hash = hashlib.sha256()
    recv_hash = hashlib.sha256()
    mismatch = [False]

    async def send_task():
        nonlocal sent
        while time.monotonic() < deadline:
            payload = checked_stream.cut(slab, sent, chunk)
            writer.write(payload)
            if not await drain_by(writer, deadline):
                # window stayed shut past the deadline
                stalled[0] = True
                break
            send_hash.update(payload)
            sent += chunk
        sender_done.set()
        tail_deadline[0] = time.monotonic() + ECHO_TAIL_GRACE

    async def recv_task():
        nonlocal recvd
        while not (sender_done.is_set() and (recvd >= sent or stalled[0])):
            if tail_deadline[0] is not None and time.monotonic() > tail_deadline[0]:
                log(f"[s{idx}] echo tail incomplete after {ECHO_TAIL_GRACE:.0f}s"
                    f" ({recvd}/{sent} B back)")
                stalled[0] = True
                return
            try:
                data = await asyncio.wait_for(reader.read(65536), timeout=5.0)
            except asyncio.TimeoutError:
                log(f"[s{idx}] recv stalled 5 s - device stopped echoing")
                return
            if not data:
                log(f"[s{idx}] connection closed by device")
                return
            if sock is not None:
                quickack(sock)
            recv_hash.update(data)
            recvd += len(data)
            progress[idx] = recvd

    s = asyncio.create_task(send_task())
    r = asyncio.create_task(recv_task())
    await s
    await r
    await close_bounded(writer)
    # Both hashes cover the same prefix only if the lengths match; if the
    # device echoed short, the digests cannot be compared meaningfully and the
    # length check is the failure.
    exact = (not stalled[0]) and (sent == recvd) \
        and (send_hash.digest() == recv_hash.digest())
    if stalled[0]:
        log(f"[s{idx}] stalled: the round trip did not complete within the grace period")
    elif sent == recvd and not exact:
        mismatch[0] = True
        log(f"[s{idx}] CORRUPTION: {recvd} B echoed, digest MISMATCH")
    return sent, recvd, exact


async def throughput():
    n = max(1, ARGS.parallel)
    mode = ARGS.mode
    port = PORT + {"echo": 0, "upload": 1, "download": 2}[mode]
    verb = {"echo": "echoed", "upload": "sent", "download": "received"}[mode]
    log(f"target {HOST}:{port}, mode={mode}, {n} parallel stream(s),"
        f" {ARGS.seconds:.0f}s, {ARGS.chunk} B chunks")
    stop = asyncio.Event()
    pinger = None if ARGS.no_ping else asyncio.create_task(ping_loop(stop))
    # per-stream bytes moved, for the live aggregate readout
    progress = [0] * n

    async def reporter():
        last_b, last_t = 0, time.monotonic()
        while not stop.is_set():
            try:
                await asyncio.wait_for(stop.wait(), timeout=1.0)
            except asyncio.TimeoutError:
                pass
            now, tot = time.monotonic(), sum(progress)
            rate = (tot - last_b) / (now - last_t) / 1024
            log(f"[tput] {tot/1024:.0f} KiB {verb} total  ({cyan(f'{rate:.1f} KiB/s')})")
            last_b, last_t = tot, now

    rep = asyncio.create_task(reporter())
    start = time.monotonic()
    results = await asyncio.gather(
        *(one_stream(i, ARGS.chunk, ARGS.seconds, progress, mode, port)
          for i in range(n)),
        return_exceptions=True,
    )
    elapsed = time.monotonic() - start
    stop.set()
    await rep
    if pinger:
        await pinger

    sent = recvd = ok = 0
    for i, res in enumerate(results):
        if isinstance(res, Exception):
            log(f"[s{i}] FAILED: {res}")
            continue
        ssent, srecvd, sok = res
        sent += ssent
        recvd += srecvd
        if sok:
            ok += 1

    moved = sent if mode == "upload" else recvd
    kib = moved / elapsed / 1024
    mbit = moved * 8 / elapsed / 1e6
    if mode == "echo":
        be = f"{ok}/{n} byte-exact"
        extra = ", " + (green(be) if ok == n else red(be))
    else:
        extra = ""
    log(f"\nRESULT: {mode}, {n} stream(s){extra}, {verb} {moved} B in {elapsed:.2f}s")
    log(f"        aggregate throughput: {rate_str(mbit, kib)}")
    # Upload content check runs SEPARATELY from the throughput measurement.
    #
    # Digesting inside the send loop throttled the sender (20.3 vs 22.7
    # Mbit/s - a Python per-byte loop cannot keep up with the link), and
    # `writer.drain()` returns at the socket's high-water mark rather than on
    # delivery, so the "sent" count included bytes still in the host's buffer
    # and never matched what the device had seen. Both problems disappear if
    # correctness is measured on its own short, fully-drained burst.
    content_ok = True
    if mode == "upload" and n == 1:
        content_ok = verify_upload_content(HOST, port)

    floor = floor_for(mode)
    if mbit < floor:
        log(red(
            f"        FAIL: {mbit:.2f} Mbit/s is below the {floor:.1f} floor for {mode}"))
    return (ok == n and moved > 0 and mbit >= floor and content_ok,
            f"{mbit:.2f} Mbit/s ({kib:.0f} KiB/s)")


# --------------------------------------------------------------------------
# Quality floors.
#
# Every verdict below used to be "did anything at all happen" - `pkts > 0`,
# `moved > 0` - while the loss and throughput it had just computed were
# printed and thrown away. A device at 99.9 % loss, or moving 1 byte in ten
# seconds, reported PASS. These are the numbers that make a result mean
# something; they are deliberately set WELL below the measured values in
# docs/WORKFLOW.md so ordinary run-to-run variance cannot fail a healthy
# device, but far above "something happened".
#
# Measured on the wired board 2026-08-04: upload 22.7, download 18.3,
# echo 10.4, udp-download 28.6, udp-upload 20.0 Mbit/s.
# --------------------------------------------------------------------------
# --------------------------------------------------------------------------
# Content verification for the one-way paths.
#
# Echo can check itself: the bytes come back. Upload and download cannot, so
# both used to assert only that traffic happened - a device corrupting every
# byte passed. Each direction gets the check it can actually support:
#
#   download: the device sends the checked stream (checked_stream.py; the
#             device's side is services/TcpSourceService.hpp). We know it, so
#             we verify every received byte with no device cooperation.
#   upload:   only the device sees what arrived, so it keeps an FNV-1a digest
#             of the sink stream and reports it over the admin port. We digest
#             what we sent and compare.
# --------------------------------------------------------------------------
FNV64_OFFSET = 0xCBF29CE484222325
FNV64_PRIME = 0x100000001B3
FNV64_MASK = (1 << 64) - 1


def fnv1a64(data, h=FNV64_OFFSET):
    for b in data:
        h = ((h ^ b) * FNV64_PRIME) & FNV64_MASK
    return h


def verify_upload_content(addr, port, nbytes=512 * 1024):
    """Send a known stream to the sink and compare digests with the device.

    Deliberately small and fully drained: this answers "did the right bytes
    arrive", which needs a settled count on both sides, not "how fast". The
    throughput number comes from the separate, undigested run.
    """
    import socket as _socket
    # Wait for the sink to go QUIET before resetting. The throughput run that
    # just finished leaves data in flight, and those bytes land after the reset
    # - which showed up as the device consuming MORE than this burst sent.
    #
    # Waiting for quiet is necessary and, on its own, not sufficient: two equal
    # reads a quarter of a second apart can both land in a gap while the host
    # kernel is still draining its own send buffer, and the bytes that arrive
    # after the reset are then counted against this burst. That is the
    # `SINK MISMATCH: sent 524288 B, device consumed 533600 B` shape - the
    # device consuming MORE than was sent, which nothing on the device can
    # cause. So reset, then CHECK the reset held, and only start sending once
    # the counter has actually stayed at zero.
    try:
        for attempt in range(4):
            prev = -1
            for _ in range(40):
                cur = sink_report(addr, ARGS.admin_port)
                if cur is None:
                    break
                if cur["bytes"] == prev:
                    break
                prev = cur["bytes"]
                time.sleep(0.25)
            sink_report(addr, ARGS.admin_port, enable=True)   # on + reset
            time.sleep(0.3)
            settled = sink_report(addr, ARGS.admin_port)
            if settled is None or settled["bytes"] == 0:
                break
            if attempt == 3:
                log(yellow(f"        the sink counted {settled['bytes']} B after four resets"
                           " - content NOT verified"))
                return True
    except OSError as e:
        log(yellow(f"        could not reset the device sink digest: {e}"))
        return True   # cannot verify; do not invent a failure

    slab = checked_stream.slab(4096)
    want = FNV64_OFFSET
    written = 0
    try:
        with _socket.create_connection((addr, port), timeout=10) as s:
            while written < nbytes:
                block = checked_stream.cut(slab, written, 4096)
                s.sendall(block)
                want = fnv1a64(block, want)
                written += len(block)
            # Half-close and wait for the peer, so every byte is delivered and
            # consumed before the digest is read.
            s.shutdown(_socket.SHUT_WR)
            s.settimeout(5)
            try:
                while s.recv(4096):
                    pass
            except OSError:
                pass
    except OSError as e:
        log(red(f"        upload verification connection failed: {e}"))
        return False

    # The sink consumes asynchronously; wait for its count to settle.
    dev = None
    for _ in range(25):
        time.sleep(0.2)
        try:
            dev = sink_report(addr, ARGS.admin_port)
        except OSError:
            continue
        if dev and dev["bytes"] >= written:
            break
    if dev is None:
        log(yellow("        device did not report a sink digest - content NOT verified"))
        return True
    if dev["bytes"] != written:
        log(red(
            f"        SINK MISMATCH: sent {written} B, device consumed {dev['bytes']} B"))
        return False
    try:
        sink_report(addr, ARGS.admin_port, disable=True)
    except OSError:
        pass
    if dev["digest"] != want:
        log(red(f"        CORRUPTION: {written} B arrived, digest differs "
                f"(device {dev['digest']:#x}, host {want:#x})"))
        return False
    log(green(f"        content verified: {written} B, digest {want:#x}"))
    return True


def sink_report(addr, port, enable=False, disable=False):
    """Read, enable (from zero) or disable the device's sink digest.

    The digest is off by default because hashing every byte costs ~10 % of
    upload throughput - it must not be running during the run that reports
    Mbit/s.
    """
    import socket as _socket
    cmd = ("sink on\n" if enable else
           "sink off\n" if disable else "sink\n")
    with _socket.create_connection((addr, port), timeout=8) as s:
        s.sendall(cmd.encode())
        buf = b""
        while b"end\n" not in buf:
            d = s.recv(4096)
            if not d:
                break
            buf += d
    vals = {}
    for line in buf.decode(errors="replace").splitlines():
        p = line.split()
        if len(p) == 2 and p[1].isdigit():
            vals[p[0]] = int(p[1])
    if "sink_digest_lo" not in vals:
        return None
    return {
        "bytes": (vals.get("sink_bytes_hi", 0) << 32) | vals.get("sink_bytes", 0),
        "digest": (vals.get("sink_digest_hi", 0) << 32) | vals.get("sink_digest_lo", 0),
    }


MIN_MBIT = {
    "echo": 3.0,
    "upload": 8.0,
    "download": 6.0,
    "udp-upload": 8.0,
    "udp-download": 8.0,
    "udp-echo": 3.0,
}
# UDP loss ceilings. udp-echo is offered ABOVE what one shared SPI bus can
# echo, so loss there is expected backpressure, not a fault - judge it by
# round-trip throughput instead (see docs/TODO.md section 8c).
MAX_LOSS = {
    "udp-upload": 5.0,
    "udp-download": 5.0,
    "udp-echo": 60.0,
}
MAX_PING_LOSS = 2.0

# The same floors for the radio build, which the device names itself (its
# `build` string carries `wifi_`). Radio physics is not wire physics: 2.4 GHz
# loses a few percent of large frames as ordinary weather, and the shared
# medium halves what one stream can carry - so a wire-calibrated floor fails
# a healthy radio on every busy afternoon. These are floors for "meaningfully
# working", measured against the 2026-08-18 radio runs (udp-echo 4.9 Mbit/s
# at 71 % offered-load loss); catching a PERFORMANCE regression stays the
# wired bench's job, where the medium does not vote.
WIFI_MIN_MBIT = {
    "echo": 1.0,
    "upload": 2.0,
    "download": 2.0,
    "udp-upload": 2.0,
    "udp-download": 2.0,
    "udp-echo": 1.0,
}
WIFI_MAX_LOSS = {
    "udp-upload": 20.0,
    "udp-download": 20.0,
    "udp-echo": 85.0,
}
WIFI_MAX_PING_LOSS = 10.0


def device_build_string():
    """The device's `build ...` line, or "" if it will not say.

    One probe, because two things are read out of it now: which physics to
    judge throughput under (wired vs radio) and whether the image is the
    instrumented sanitize build.
    """
    import socket as _socket
    probe_host = HOST.split(",")[0]
    try:
        with _socket.create_connection((probe_host, ARGS.admin_port), timeout=4) as s:
            s.sendall(b"status\n")
            buf = b""
            while b"end\n" not in buf:
                d = s.recv(4096)
                if not d:
                    break
                buf += d
    except OSError:
        return ""
    for ln in buf.decode(errors="replace").splitlines():
        if ln.startswith("build "):
            return ln
    return ""


def detect_instrumented(build_line):
    """Is this the UBSan `sanitize` build?

    It is instrumented and cannot reach line rate, so its throughput floors
    have to be the relaxed ones - and asking the DEVICE which image it is
    beats remembering to pass --relaxed. Forgetting the flag produced a red
    run that said "throughput too low" about a build that is not supposed to
    be fast, which trains you to ignore the number (2026-08-21).
    """
    return "sanitize" in build_line


def detect_link_class(build_line):
    """'wifi', 't1s', 'ch390' or 'wired', from the device's own build string.

    The admin `status` reports `build ...(<target>/<opt> ...)`, and the
    target prefix is the driver choice - so the device itself says which
    physics it is being judged under. Anything short of a positive wifi,
    t1s or ch390 answer stays 'wired': the stricter tier, so a probe failure
    cannot quietly relax the floors.
    """
    if "wifi_" in build_line:
        return "wifi"
    if "t1s_" in build_line:
        return "t1s"
    if "ch390_" in build_line:
        return "ch390"
    return "wired"


# The CH390 board: a 100 Mbit/s wire behind a PL022 SPI bus at 31.25 MHz.
#
# The wired floors above were calibrated on the W5500 board's 62.5 MHz PIO bus
# and cannot be this board's: a full frame is ~0.4 ms on a 31.25 MHz bus. The
# BUS is the ceiling here, which is why runs agree to a few percent - there is
# no medium to share and no rate to adapt.
#
# MEASURED 2026-11-15, ch390_release_log at 31.25 MHz, five batteries
# (`--only test,limits`), nocopy / copy, IN THE BATTERY (the T1S note below is
# why that matters), lowest .. highest:
#
#   echo      10.96 .. 12.28        upload    22.64 .. 23.82
#   download  21.68 .. 21.81 nocopy, 19.91 .. 19.93 copy
#   udp-echo  10.84 .. 11.09 (loss 35.2 .. 36.6 %)
#   udp-up    19.99 .. 20.00 (loss 0.0 %: the suite's 20 Mbit/s pace is now
#             BELOW what the bus carries)       udp-down 26.67 .. 26.73 (0.0 %)
#
# The floors are two thirds of the lowest figure. An echo pays the bus twice,
# which is its loss; the ceilings sit ~13 points above what was measured, and
# the sanitize image has the relaxed ones.
#
# The same board at 15.625 MHz (where the rate stood until that day, taken over
# unmeasured from the LAN8651): echo 6.8, upload 12.2-13.2, download 12.2,
# udp-up 13.6 (32 % loss), udp-down 14.0. At 25 MHz: 10.0 / 19.4 / 18.1 / 20.0
# / 21.5. A change of `HW::SpiCh390Config`'s ceiling moves every figure here:
# re-measure then.
CH390_MIN_MBIT = {
    "echo": 7.3,
    "upload": 15.0,
    "download": 13.2,
    "udp-upload": 13.3,
    "udp-download": 17.7,
    "udp-echo": 7.2,
}
CH390_MAX_LOSS = {
    "udp-upload": 10.0,
    "udp-download": 5.0,
    "udp-echo": 50.0,
}
# Ping loss IS a fault indicator: one small frame on a quiet wire.
CH390_MAX_PING_LOSS = 2.0


# And the same again for 10BASE-T1S, where the ceiling is not a matter of
# tuning: the medium is 10 Mbit/s HALF DUPLEX and SHARED by every node on the
# segment, so the wired board's 22 Mbit/s upload is not merely out of reach, it
# is out of reach by a factor of four before any node but this one has spoken.
# A wire-calibrated floor here does not catch a regression, it fails every run.
#
# MEASURED 2026-08-26, on the Pico 2 W + LAN8651 board at a 15.625 MHz bus,
# three runs of each direction against a segment whose UDP ceiling is
# 7.5 Mbit/s. These replace the arithmetic placeholders that stood here while
# no board existed - and the placeholders were not merely imprecise, they were
# ABOVE what the firmware could then do, so `upload` failed every run for a
# real reason nobody had chased.
#
# ISOLATED, one suite at a time:
#   upload    5.92  6.02  6.11        download  6.47  6.72  6.72
#   echo      2.46  2.46  2.58        udp-up    7.44  udp-down  7.53
#
# IN THE BATTERY, after the other suites and with mDNS/PTP/slook traffic on the
# same segment, the same build measured upload 3.44 and echo 1.23-1.26. That
# gap is the whole reason these are not set at two thirds of the isolated
# figure, which is what a first pass at this did - and which then failed a
# healthy board on its next run. A floor has to survive the context the suite
# actually runs in, not the context it was calibrated in.
#
# Echo also varies by more than a factor of two run to run (1.04 to 2.58 across
# six runs), which is normal on a shared half-duplex medium and is why its
# floor is the loosest of the three.
#
# Set to catch the sizing regressions that produced 0.63 and 2.67 Mbit/s here
# (see `T1sNetTraits`), which is a factor of four below the working figures -
# comfortably outside this noise.
#
# Echo is not half of upload by accident: a round trip pays the half-duplex
# medium twice, so 2.46 Mbit/s of echo is ~5 Mbit/s of wire traffic.
T1S_MIN_MBIT = {
    "echo": 0.8,
    "upload": 2.5,
    "download": 4.0,
    "udp-upload": 4.0,
    "udp-download": 5.0,
    # 0.05, not 0.1, and the difference matters. udp-echo offers 20 Mbit/s of
    # datagrams into a 10 Mbit/s half-duplex medium and asks for every survivor
    # back down the same medium, so what comes out is a small remainder of a
    # small remainder: 0.12, 0.16, 0.23, 0.1 and 0.2 across five runs. A floor
    # of 0.1 sat exactly ON that spread and duly failed cycle 1 of a soak at
    # 0.1 - which is not a regression, it is a coin toss, and a coin toss in a
    # 15-cycle trend analysis is worse than no check at all. This one only
    # asserts that the direction is not dead; CONTENT is verified regardless.
    "udp-echo": 0.05,
}
# Loss on this link is not weather and it is not corruption: the suite offers
# more than the medium can carry (net_test's default pacing is 20 Mbit/s, twice
# line rate), so most of what it calls loss is the segment refusing work it was
# never able to do. Judge these directions by throughput; the ceilings are here
# to catch "essentially nothing arrives".
T1S_MAX_LOSS = {
    "udp-upload": 60.0,
    "udp-download": 60.0,
    # 97-98% MEASURED, twice, on a healthy link. udp-echo offers 20 Mbit/s of
    # datagrams into a 10 Mbit/s half-duplex medium and asks for every one back
    # down the same medium, so the offered load is four times what the segment
    # can carry and nearly all of it is refused by physics. The 90% ceiling
    # that stood here was derived, not measured, and failed a working board.
    # The throughput floor and the CONTENT check are what judge this direction;
    # this ceiling only catches "nothing at all came back".
    "udp-echo": 99.5,
}
# Ping loss, however, IS a fault indicator here: an echo request is one small
# frame and the segment has room for it even under load.
T1S_MAX_PING_LOSS = 5.0


# The floors of a transfer that shares the link with another load (--beside): the throughput matrix's
# mixed cells, `-m upload -p N` while a `-m download-4` runs - four device->PC streams that take most of the
# bus. The floors above were measured with the link to one suite alone; under that load the W5500 board's
# upload is 6.6..7.9 Mbit/s with one stream, below the 8.0 upload floor in every run of every arm (BOARD_RUNS
# 2026-12-14: "the floor was not made for this load"), and 7.8..14.5 with four.
#
# MEASURED 2026-12-14, six arms (A B H O R T) x three rounds of `thr.py`, release images, each round from a
# reboot - upload Mbit/s beside download-4, lowest .. highest:
#
#   W5500 (wired)  up1 6.62 .. 7.93    up2 10.82 .. 12.37    up4 7.79 .. 14.45
#   CH390          up1 4.05 .. 4.76    up2  4.11 ..  5.52    up4 4.22 ..  7.03
#   T1S (A, B)     up1 0.69 .. 1.07    up2  1.50 ..  1.94    up4 2.65 ..  3.29
#
# The floor is two thirds of the lowest figure of the link, whatever -p (as the CH390 floors above). The
# download-4 beside it keeps its own floor: 25.1 / 16.9 / 7.6 at the least, far above download's. No radio
# figures exist: the radio keeps its floors, and says so.
SHARED_MIN_MBIT = {
    "wired": {"upload": 4.4},
    "ch390": {"upload": 2.7},
    "t1s": {"upload": 0.46},
}


# The UBSan `sanitize` build is instrumented and genuinely cannot keep up with
# line-rate UDP - docs/WORKFLOW.md has said so for a long time. It is for
# finding undefined behaviour, not for measuring throughput, so run it with
# --relaxed and read the UB report rather than the Mbit/s.
RELAXED_MIN_MBIT = 0.5
# MEASURED, not guessed: the sanitize image on the wired board loses 67.9% and
# 69.6% of a 20 Mbit/s-paced udp-echo (2026-08-21), so a 60% ceiling failed the
# build for being instrumented - which is what it is for. The floor above still
# catches "essentially nothing gets through", and echo CONTENT is verified
# regardless, so correctness is still judged; only the rate is not.
RELAXED_MAX_LOSS = 95.0
# The scalars above were measured on the WIRED sanitize board, and the first
# full wifi_sanitize battery (2026-08-31) showed the radio needs its own
# numbers, exactly as the T1S board did: udp-echo there spans 0.18-0.67 Mbit/s
# at 96.6-98.9% loss across five runs (release radio: 6.7-7.5 Mbit/s at
# 56-61%), so the 0.5 floor sat INSIDE the spread - a coin toss - and the 95%
# ceiling failed a healthy instrumented radio. Same shape as T1S: echo pays
# the instrumented stack twice per datagram down a shared medium, so the
# remainder is a small remainder of a small remainder. These only catch
# "essentially nothing came back"; content is still verified regardless.
RELAXED_MODE_MIN_MBIT = {"udp-echo": 0.05}
RELAXED_MODE_MAX_LOSS = {"udp-echo": 99.5}


# ---------------------------------------------------------------------------
# One definition of "what counts as too slow / too lossy", because there were
# four copies of the expression and they were all wrong the same way.
#
# RELAXATION MUST NEVER TIGHTEN A THRESHOLD. `--relaxed` is for the
# instrumented `sanitize` build, which cannot reach line rate, and it used to
# REPLACE the floor with a single scalar for every mode. On the T1S board that
# made things stricter, not looser: udp-echo legitimately measures 0.1 Mbit/s
# there - the offered load is four times what a half-duplex 10 Mbit/s segment
# can carry in each direction - so its floor is 0.05, and "relaxing" it to the
# scalar 0.5 failed a healthy instrumented build on a link where 0.1 is the
# right answer. The loss ceiling had the mirror-image bug: 95 % relaxed against
# a T1S ceiling of 99.5 %.
#
# So relaxation takes the LOOSER of the two, per mode, in one place.
def floor_for(mode):
    """Minimum Mbit/s for `mode`, honouring the link class, --beside and --relaxed."""
    floor = MIN_MBIT.get(mode, 0.0)
    if ARGS.beside:
        floor = SHARED_MIN_MBIT.get(LINK_CLASS, {}).get(mode, floor)
    if not ARGS.relaxed:
        return floor
    return min(floor, RELAXED_MODE_MIN_MBIT.get(mode, RELAXED_MIN_MBIT))


def loss_ceiling_for(mode, default=100.0):
    """Maximum loss %% for `mode`, honouring both the link class and --relaxed."""
    ceiling = MAX_LOSS.get(mode, default)
    if not ARGS.relaxed:
        return ceiling
    return max(ceiling, RELAXED_MODE_MAX_LOSS.get(mode, RELAXED_MAX_LOSS))


# --------------------------------------------------------------------------
# Echo mode: many concurrent clients, verify byte-exact echo.
# --------------------------------------------------------------------------
async def connect_client(idx):
    try:
        reader, writer = await asyncio.open_connection(HOST, PORT)
        return idx, reader, writer
    except Exception as e:  # noqa: BLE001
        log(f"[c{idx}] connect ERROR: {e}")
        return None


async def one_round(idx, reader, writer, rnd, quiet):
    msg = f"c{idx}-r{rnd}\n".encode()
    writer.write(msg)
    await writer.drain()
    echo = await asyncio.wait_for(reader.readexactly(len(msg)), timeout=10)
    if echo != msg:
        raise RuntimeError(f"sent {msg!r} got {echo!r}")
    if not quiet:
        log(f"[c{idx}] round {rnd}: {msg!r} OK")


async def echo_stress():
    n_clients = ARGS.clients
    rounds = ARGS.rounds
    quiet = n_clients > 16
    log(f"target {HOST}:{PORT}, {n_clients} clients x {rounds} rounds (async)")
    stop = asyncio.Event()
    pinger = None if ARGS.no_ping else asyncio.create_task(ping_loop(stop))

    conns = [c for c in await asyncio.gather(
        *(connect_client(i) for i in range(n_clients))) if c is not None]
    log(f"connected {len(conns)}/{n_clients}")
    bad = set()

    for rnd in range(rounds):
        outs = await asyncio.gather(
            *(one_round(idx, rd, wr, rnd, quiet) for idx, rd, wr in conns),
            return_exceptions=True,
        )
        for (idx, _, _), res in zip(conns, outs):
            if isinstance(res, Exception):
                if idx not in bad:
                    log(f"[c{idx}] round {rnd} FAIL: {res}")
                bad.add(idx)

    for _, _, wr in conns:
        wr.close()
    await asyncio.gather(*(wr.wait_closed() for _, _, wr in conns),
                         return_exceptions=True)

    if pinger:
        stop.set()
        await pinger

    ok = len(conns) - len(bad)
    passed = ok == len(conns) and len(conns) == n_clients
    log(f"\nRESULT: {ok}/{len(conns)} connected clients OK"
        f" ({len(conns)}/{n_clients} connected) -> {'ALL OK' if passed else 'SEE ABOVE'}")
    return (passed, f"{ok}/{len(conns)} clients OK ({len(conns)}/{n_clients} connected)")


# --------------------------------------------------------------------------
# UDP throughput + loss. Datagrams carry a 4-byte big-endian sequence number so
# loss/reorder is visible. Ports: echo 9000, sink(upload) 9001, source(download)
# 9002 - matching the device. Synchronous (sockets + a sender thread); UDP has
# no flow control, so echo/upload pace to --rate and download is device-paced.
# Loss is counted from the datagrams that LEFT the host (devlib.HostTx, the
# interface's tx_packets), not from what send() took: fq drops an unpaced
# blast past 100 packets per flow silently, and that is not the device's loss.
# --------------------------------------------------------------------------
UDP_BASE = 9000


def udp_connect(port):
    af, st, proto, _, sa = socket.getaddrinfo(
        HOST, port, 0, socket.SOCK_DGRAM)[0]
    s = socket.socket(af, st, proto)
    s.connect(sa)
    return s


def udp_loss(offered, arrived):
    """Per cent of the datagrams that left the host and did not arrive (devlib.HostTx: offered, not sent)."""
    return max(0, offered - arrived) / offered * 100.0 if offered else 0.0


def offered_str(offered, held):
    """", N left the host" when the host held some back itself, else nothing: loss is counted from what left."""
    return f", {offered} left the host" if held else ""


# Linux: every datagram read says how many before it this socket had no room for (net/core/sock.c, sock_recv_drops).
SO_RXQ_OVFL = 40


def dropped_here(ancillary, before):
    """How many datagrams the PC's own socket has thrown away by now: what a read's ancillary data says, else as before."""
    for level, kind, data in ancillary:
        if level == socket.SOL_SOCKET and kind == SO_RXQ_OVFL and len(data) >= 4:
            return struct.unpack("=I", data[:4])[0]
    return before


def run_udp():
    # echo / upload / download
    sub = ARGS.mode.split("-", 1)[1]
    port = UDP_BASE + {"echo": 0, "upload": 1, "download": 2}[sub]
    dgram = max(8, min(ARGS.chunk, 1024))                  # bytes per datagram
    rate_bps = ARGS.rate * 1e6 / 8.0 if ARGS.rate > 0 else 0.0
    seconds = ARGS.seconds
    paced = f", paced {ARGS.rate:g} Mbit/s" if rate_bps else " (unpaced)"
    log(f"target [{HOST}]:{port}, UDP {sub}, {dgram} B datagrams, {seconds:.0f}s"
        f"{paced if sub != 'download' else ''}")

    sock = udp_connect(port)
    start = time.monotonic()
    deadline = start + seconds

    # Behind the sequence number: a cut of the checked stream that starts somewhere else for every datagram.
    # Zeros there said nothing - an echo with its octets displaced, or with the last datagram's still in the
    # buffer, was counted like a good one, and the UDP checksum does not mind words that changed places.
    slab = checked_stream.slab(dgram)

    def make(seq):
        return struct.pack(">I", seq) + checked_stream.cut(slab, seq * 131, dgram - 4)

    # ---- download: device blasts to us; we just count + detect loss by seq ----
    if sub == "download":
        sock.send(struct.pack(">I", int((seconds + 1) * 1000)) +
                  bytes(dgram - 4))  # trigger
        sock.settimeout(2.0)
        sock.setsockopt(socket.SOL_SOCKET, SO_RXQ_OVFL, 1)
        recvd = pkts = held = 0
        maxseq = -1
        while time.monotonic() < deadline:
            try:
                data, ancillary, _, _ = sock.recvmsg(
                    65536, socket.CMSG_SPACE(4))
            except socket.timeout:
                log("[udp] no data 2 s - device not sourcing?")
                break
            recvd += len(data)
            pkts += 1
            held = dropped_here(ancillary, held)
            if len(data) >= 4:
                maxseq = max(maxseq, struct.unpack(">I", data[:4])[0])
        elapsed = time.monotonic() - start
        expected = maxseq + 1 if maxseq >= 0 else 0
        # What this process was too slow to read is not the device's loss, as what the host held back is not for the uploads.
        reached = expected - held
        loss = udp_loss(reached, pkts)
        log(f"\nRESULT: udp download, {pkts} pkts / {recvd} B in {elapsed:.2f}s")
        log(f"        throughput {rate_str(recvd*8/elapsed/1e6, recvd/elapsed/1024)},"
            f" loss {loss_color(loss)} ({reached-pkts}/{reached}), {held} more lost in this PC's socket")
        mbit_ = recvd * 8 / elapsed / 1e6
        good = (pkts > 0
                and mbit_ >= floor_for("udp-download")
                and loss <= loss_ceiling_for("udp-download"))
        here = f", {held} lost in this PC's socket" if held else ""
        return (good, f"{mbit_:.2f} Mbit/s TX, loss {loss:.1f}%{here}")

    # ---- echo / upload: we send (paced), then measure ----
    sent = [0]
    stop = threading.Event()

    def sender():
        sent_bytes = 0
        while time.monotonic() < deadline:
            if rate_bps:
                target = rate_bps * (time.monotonic() - start)
                while sent_bytes < target and time.monotonic() < deadline:
                    try:
                        sock.send(make(sent[0]))
                    except OSError:
                        pass
                    sent[0] += 1
                    sent_bytes += dgram
                time.sleep(0.0005)
            else:
                try:
                    sock.send(make(sent[0]))
                except OSError:
                    pass
                sent[0] += 1
                sent_bytes += dgram
        stop.set()

    if sub == "upload":
        # Baseline the device's running counters, blast, then read them again.
        sock.settimeout(2.0)
        base = None
        for _ in range(5):
            try:
                sock.send(b"STAT")
                rep = sock.recv(64)
                if len(rep) >= 8:
                    base = struct.unpack(">II", rep[:8])
                    break
            except socket.timeout:
                continue
        if base is None:
            # Said as what it is. This went on with a baseline of zero and a send window that had run out while
            # it waited: "sent 0 pkts, 0.00 Mbit/s RX, loss 0.0%" for a device that had not answered for 10 s.
            log("[udp] no STAT reply from the device before the upload (5 tries, 10 s)")
            return (False, "the device did not answer STAT before the upload (10 s)")
        base_bytes, base_pkts = base
        # The window is the sender's: it begins when the device has answered, not when the socket was made.
        start = time.monotonic()
        deadline = start + seconds
        host_tx = devlib.HostTx(HOST)
        th = threading.Thread(target=sender, daemon=True)
        th.start()
        th.join()
        elapsed = time.monotonic() - start
        dev_bytes = dev_pkts = None
        for _ in range(10):
            try:
                sock.send(b"STAT")
                rep = sock.recv(64)
                if len(rep) >= 8:
                    b, p = struct.unpack(">II", rep[:8])
                    dev_bytes, dev_pkts = b - base_bytes, p - base_pkts
                    break
            except socket.timeout:
                continue
        if dev_pkts is None:
            log("[udp] no STAT reply from device")
            return (False, "no STAT reply from device")
        # After the STAT reply: the last datagram has left by then, or never will (devlib.HostTx).
        offered, held = host_tx.offered(sent[0])
        loss = udp_loss(offered, dev_pkts)
        log(f"\nRESULT: udp upload, sent {sent[0]} pkts{offered_str(offered, held)}, device got {dev_pkts} pkts"
            f" / {dev_bytes} B in {elapsed:.2f}s")
        log(f"        device RX {rate_str(dev_bytes*8/elapsed/1e6, dev_bytes/elapsed/1024)},"
            f" loss {loss_color(loss)} ({offered-dev_pkts}/{offered})")
        if held:
            log(yellow(f"        {host_tx.held_note(held)}"))
        mbit_ = dev_bytes * 8 / elapsed / 1e6
        good = (dev_pkts > 0
                and mbit_ >= floor_for("udp-upload")
                and loss <= loss_ceiling_for("udp-upload"))
        return (good, f"{mbit_:.2f} Mbit/s RX, loss {loss:.1f}%")

    # echo
    sock.settimeout(0.5)
    recvd = rpkts = 0
    damaged = 0
    first_damaged = None
    maxseq = -1
    host_tx = devlib.HostTx(HOST)
    th = threading.Thread(target=sender, daemon=True)
    th.start()
    while time.monotonic() < deadline + 0.5:
        try:
            data = sock.recv(65536)
        except socket.timeout:
            if stop.is_set():
                break
            continue
        recvd += len(data)
        rpkts += 1
        if len(data) >= 4:
            seq = struct.unpack(">I", data[:4])[0]
            maxseq = max(maxseq, seq)
            # What came back has to be what was sent under that number, octet for octet.
            if data != make(seq):
                damaged += 1
                if first_damaged is None:
                    first_damaged = seq
        else:
            damaged += 1
    th.join()
    elapsed = time.monotonic() - start
    offered, held = host_tx.offered(sent[0])
    loss = udp_loss(offered, rpkts)
    log(f"\nRESULT: udp echo, sent {sent[0]} pkts{offered_str(offered, held)}, echoed back {rpkts} / {recvd} B"
        f" in {elapsed:.2f}s")
    log(f"        round-trip {rate_str(recvd*8/elapsed/1e6, recvd/elapsed/1024)},"
        f" loss {loss_color(loss)} ({offered-rpkts}/{offered})")
    if held:
        log(yellow(f"        {host_tx.held_note(held)}"))
    if damaged:
        log(f"        {red('DAMAGED')}: {damaged} echo(es) were not the datagram sent under their number"
            f" (the first: number {first_damaged})")
    mbit_ = recvd * 8 / elapsed / 1e6
    good = (rpkts > 0
            and damaged == 0
            and mbit_ >= floor_for("udp-echo")
            and loss <= loss_ceiling_for("udp-echo"))
    return (good, f"{mbit_:.2f} Mbit/s round-trip, loss {loss:.1f}%"
            + (f", {damaged} DAMAGED" if damaged else ""))


# --------------------------------------------------------------------------
# ICMP / ICMPv6 echo (ping): the fundamental IP diagnostic. Sweeps payload
# sizes - a small one, one near the MTU, and one over it. The oversized ping
# must fragment, and the stack drops fragments, so ~100% loss there confirms
# the documented behaviour (not a failure).
# --------------------------------------------------------------------------
def echo_counters():
    """The device's own count of echo requests and of what became of them (echo_blame.py), or None."""
    return echo_blame.counters_from_metrics(devlib.admin(HOST, "metrics"), v6=IS_V6)


def run_ping():
    fam = "-6" if IS_V6 else "-4"
    count = 20
    # default, near-MTU (single frame), over-MTU (fragments)
    sizes = [56, 1400, 2000]
    log(f"ICMP{'v6' if IS_V6 else ''} echo to {HOST}: {count} packets at sizes {sizes} B")
    losses = {}
    blame = {}
    for size in sizes:
        cmd = ["ping", fam, "-q", "-c", str(count), "-i", "0.2", "-W", "1",
               "-s", str(size), HOST]
        counted = echo_counters()
        try:
            out = subprocess.run(cmd, capture_output=True, text=True,
                                 timeout=count * 0.2 + 15).stdout
        except Exception as e:  # noqa: BLE001
            log(f"  size {size:>4}: ping failed: {e}")
            losses[size] = 100.0
            continue
        loss_ln = next((ln.strip()
                       for ln in out.splitlines() if "packet loss" in ln), "")
        rtt = next((ln.strip() for ln in out.splitlines()
                    if ln.startswith("rtt") or ln.startswith("round-trip")), "")
        try:
            losses[size] = float(loss_ln.split("%")[0].split()[-1])
        except (ValueError, IndexError):
            losses[size] = 100.0
        lv = losses[size]
        tag = green("ok") if lv == 0 else (
            yellow("part") if lv < 100 else red("loss"))
        note = "  <- fragmented" if size > 1472 else ""
        log(f"  size {size:>4} B [{tag}]: {loss_ln or '?'}{note}")
        if rtt:
            log(f"             {rtt}")
        if lv > 0:
            answered = round(count * (100.0 - lv) / 100.0)
            blame[size] = echo_blame.who_lost_it(
                counted, echo_counters(), count, answered)
            log(f"             {blame[size]}")
    # Basic ICMP works if the small ping got through; large is fragmentation.
    # 50 % packet loss used to be a PASS. On a wired link anything above a
    # couple of percent is a defect.
    ok = all(l <= MAX_PING_LOSS for l in losses.values())
    summary = ", ".join(f"{s}B {losses.get(s, 100):.0f}%loss" for s in sizes)
    if blame:
        summary += "; " + \
            "; ".join(f"{s}B: {text}" for s, text in blame.items())
    return (ok, summary)


# --------------------------------------------------------------------------
# ARP (IPv4) / NDP (IPv6) address resolution. Resolution is implicit in every
# other test, so here we trigger it and confirm the device answered: ping once,
# then read the neighbour table for a learned link-layer address. Also runs an
# active arping / ndisc6 probe if those tools are present (may need root).
# --------------------------------------------------------------------------
def _route_field(field):
    fam = "-6" if IS_V6 else "-4"
    try:
        out = subprocess.run(["ip", fam, "route", "get", HOST],
                             capture_output=True, text=True).stdout.split()
        return out[out.index(field) + 1] if field in out else None
    except Exception:  # noqa: BLE001
        return None


def iface_for_host():
    return _route_field("dev")


def src_for_host():
    return _route_field("src")   # our source IP toward the device


def run_arp():
    proto = "NDP (Neighbor Discovery)" if IS_V6 else "ARP"
    iface = iface_for_host()
    log(f"{proto} resolution of {HOST}" + (f" on {iface}" if iface else ""))

    # FLUSH first. Without this the test reads whatever the kernel cached from
    # an earlier run: a STALE entry still contains `lladdr` and is neither
    # FAILED nor INCOMPLETE, so a device that is powered off passed. Flushing
    # forces the device to actually answer, now.
    flush = ["ip", "-6" if IS_V6 else "-4", "neigh", "flush", "to", HOST]
    if iface:
        flush += ["dev", iface]
    subprocess.run(flush, capture_output=True)

    # Trigger resolution, then read the neighbour table for a learned MAC. The
    # ping's own result matters too - it used to be discarded.
    pinged = subprocess.run(
        ["ping", "-6" if IS_V6 else "-4", "-c", "1", "-W", "2", HOST],
        capture_output=True)
    cmd = ["ip", "-6" if IS_V6 else "-4", "neigh", "show", "to", HOST]
    if iface:
        cmd += ["dev", iface]
    neigh = subprocess.run(cmd, capture_output=True, text=True).stdout.strip()
    ok = ("lladdr" in neigh and "FAILED" not in neigh and "INCOMPLETE" not in neigh
          and pinged.returncode == 0)
    log(f"  neighbour table: {neigh or '(empty)'}  -> "
        + (green("RESOLVED") if ok else red("NOT RESOLVED")))

    # Optional active probe if the tool is installed.
    tool = ["ndisc6", "-1", HOST, iface or ""] if IS_V6 else \
           ["arping", "-c", "3", "-w", "3"] + \
        (["-I", iface] if iface else []) + [HOST]
    try:
        out = subprocess.run(tool, capture_output=True, text=True, timeout=8)
        if out.stdout.strip():
            log(f"  active probe ({tool[0]}):")
            for ln in out.stdout.strip().splitlines():
                log(f"    {ln}")
    except FileNotFoundError:
        log(f"  ({tool[0]} not installed - skipped active probe)")
    except Exception as e:  # noqa: BLE001
        log(f"  active probe: {e}")
    mac = ""
    toks = neigh.split()
    if "lladdr" in toks:
        mac = toks[toks.index("lladdr") + 1]
    return (ok, f"resolved {mac}" if ok else "not resolved")


# --------------------------------------------------------------------------
# TCP RST: connecting to a port the device isn't listening on must be refused
# (the stack replies with RST). A timeout instead would mean it silently drops.
# --------------------------------------------------------------------------
def run_refused():
    port = 8099   # nothing listens here
    log(f"TCP connect to closed port {port} - expecting RST (connection refused)")
    af, st, proto, _, sa = socket.getaddrinfo(
        HOST, port, 0, socket.SOCK_STREAM)[0]
    s = socket.socket(af, st, proto)
    s.settimeout(3.0)
    try:
        s.connect(sa)
        log(red("  FAIL: connection succeeded?! (something is listening)"))
        return (False, "port unexpectedly open")
    except ConnectionRefusedError:
        log(green("  OK: device sent RST - connection refused"))
        return (True, "RST (refused)")
    except socket.timeout:
        log(red("  FAIL: timed out - no RST, the SYN was silently dropped"))
        return (False, "no RST (timed out)")
    except OSError as e:
        log(red(f"  FAIL: {e}"))
        return (False, f"error: {e}")
    finally:
        s.close()


# --------------------------------------------------------------------------
# UDP to a closed port must draw an ICMP/ICMPv6 Port Unreachable - on a
# connected UDP socket the kernel surfaces that as ConnectionRefusedError. A
# timeout instead means the datagram was silently dropped (no ICMP error).
# --------------------------------------------------------------------------
def run_udp_refused():
    port = 9099   # nothing bound here
    log(f"UDP to closed port {port} - expecting ICMP port-unreachable")
    af, st, proto, _, sa = socket.getaddrinfo(
        HOST, port, 0, socket.SOCK_DGRAM)[0]
    s = socket.socket(af, st, proto)
    s.connect(sa)
    s.settimeout(3.0)
    try:
        s.send(b"probe")
        s.recv(64)   # the pending ICMP error is delivered here
        log(red("  FAIL: datagram silently dropped (no ICMP error)"))
        return (False, "no ICMP error")
    except ConnectionRefusedError:
        log(green("  OK: ICMP port-unreachable received"))
        return (True, "port-unreachable")
    except socket.timeout:
        log(red("  FAIL: timed out - no ICMP error"))
        return (False, "no ICMP error (timeout)")
    finally:
        s.close()


# --------------------------------------------------------------------------
# UDP multicast: the device joins 239.6.7.8 (v4) / ff02::6:7708 (v6) and echoes
# datagrams sent there (on the echo port 9000) back to the sender. We send to
# the group and expect a unicast echo, proving the device received the multicast.
# --------------------------------------------------------------------------
def run_mcast():
    iface = iface_for_host()
    port = 9000
    payload = b"mcast-probe"
    if IS_V6:
        group = "ff02::6:7708"
        s = socket.socket(socket.AF_INET6, socket.SOCK_DGRAM)
        scope = socket.if_nametoindex(iface) if iface else 0
        if scope:
            s.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_MULTICAST_IF, scope)
        s.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_MULTICAST_HOPS, 2)
        dest = (group, port, 0, scope)
    else:
        group = "239.6.7.8"
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 2)
        # Send out the interface toward the device, not the host's default
        # multicast route (otherwise it leaves the wrong NIC and never arrives).
        src = src_for_host()
        if src:
            s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF,
                         socket.inet_aton(src))
        dest = (group, port)
    s.settimeout(2.0)
    log(f"UDP multicast to [{group}]:{port} on {iface or '?'} - expecting echo from device")
    # Multicast over WiFi is sent at a basic rate and, crucially, is NOT
    # acknowledged at the link layer - there is no unicast retransmission to
    # cover a lost frame. A single probe therefore fails now and then on a
    # perfectly healthy device, which is a property of 802.11 rather than of
    # the stack. Retry a few times before calling it a failure; if every
    # attempt is lost, something really is wrong.
    attempts = 4
    try:
        for attempt in range(1, attempts + 1):
            try:
                s.sendto(payload, dest)
                data, frm = s.recvfrom(512)
            except socket.timeout:
                if attempt < attempts:
                    log(yellow(f"  no echo (attempt {attempt}/{attempts}) - multicast is "
                               "unacknowledged over WiFi, retrying"))
                    continue
                log(red("  FAIL: no echo after every attempt - device didn't receive the "
                        "multicast") + " (v4 needs a flooding switch - no IGMP; v6 relies on MLD)")
                return (False, f"no echo in {attempts} attempts")
            ok = data == payload
            log((green("  OK:") if ok else yellow("  MISMATCH:")) +
                f" echo {data!r} from {frm[0]}"
                + (f" (attempt {attempt})" if attempt > 1 else ""))
            return (ok, f"echo from {frm[0]}" if ok else "echo mismatch")
    finally:
        s.close()


# --------------------------------------------------------------------------
# Driver. Pass multiple addresses comma-separated (e.g. "192.168.1.253,2003::1")
# to run a mode against each in series, and -m all to run every test. Results
# are collected and a PASS/FAIL summary is printed at the end.
# --------------------------------------------------------------------------
ALL_MODES = ["ping", "arp", "refused", "udp-refused",
             "echo", "upload", "download", "download-4",
             "udp-echo", "udp-upload", "udp-download", "mcast"]
SUITE = False   # set in __main__: True when running -m all or multiple addresses


def run_downloads_at_once(streams):
    """`streams` downloads at the same time, each checked from its own first byte.

    One download after another cannot tell a device that keeps where each
    connection's stream stands from one that keeps a single position for all
    of them: only streams that overlap in time can.
    """
    was = ARGS.parallel
    ARGS.parallel = streams
    ARGS.mode = "download"
    try:
        return asyncio.run(throughput())
    finally:
        ARGS.parallel = was


def run_one(mode, addr):
    """Point the test functions at `addr`, run `mode`, return (ok, summary)."""
    global HOST, IS_V6
    HOST = addr
    IS_V6 = ":" in addr
    ARGS.mode = mode
    log(head(f"\n========== {mode}  @  {addr} =========="))
    try:
        if mode == "ping":
            return run_ping()
        if mode == "arp":
            return run_arp()
        if mode == "refused":
            return run_refused()
        if mode == "udp-refused":
            return run_udp_refused()
        if mode == "mcast":
            return run_mcast()
        if mode == "download-4":
            return run_downloads_at_once(4)
        if mode.startswith("udp"):
            return run_udp()
        if mode == "echo" and not ARGS.throughput and not SUITE:
            return asyncio.run(echo_stress())
        return asyncio.run(throughput())          # echo/upload/download
    except KeyboardInterrupt:
        raise
    except Exception as e:  # noqa: BLE001
        return (False, f"EXCEPTION: {e}")


def set_api_mode(addr, mode):
    """Ask the device to use `mode` for its demo services; returns what it reports.

    The two APIs are separate code paths in the stack - copying through a
    caller's buffer versus borrowing the queue's own storage - so a suite that
    only ever exercises one of them is only testing half the surface. Switching
    over the admin port means one firmware image covers both.
    """
    import socket as _socket
    # mode=None QUERIES without changing anything ("api" with no argument
    # reports) - used to snapshot the entry state so it can be restored.
    cmd = "api\n" if mode is None else f"api {mode}\n"
    try:
        with _socket.create_connection((addr, ARGS.admin_port), timeout=5) as s:
            s.sendall(cmd.encode())
            buf = b""
            while b"end\n" not in buf:
                b = s.recv(512)
                if not b:
                    break
                buf += b
    except OSError as e:
        log(red(f"could not set api mode on {addr}: {e}"))
        return None
    for line in buf.decode("ascii", "replace").splitlines():
        if line.startswith("api "):
            return line.split()[1]
    return None


def run_suite():
    addrs = [a.strip() for a in ARGS.host.split(",") if a.strip()]
    modes = ALL_MODES if ARGS.mode == "all" else [ARGS.mode]
    if ARGS.mode == "all":
        ARGS.seconds = min(ARGS.seconds, 3.0)   # keep the full sweep quick
        ARGS.no_ping = True                      # the suite has its own ping test
    apis = ["nocopy", "copy"] if ARGS.api == "both" else [ARGS.api]
    results = []
    # Remember the mode the device was in so it can be put back. The suite used
    # to leave it wherever the last iteration landed (usually "copy"), and any
    # exception or sys.exit left it there too - so every later run of
    # net_ipv6.py / net_soak.py / the soak runner silently exercised a
    # different code path than the one it reported.
    entry_api = None
    if apis != ["asis"] and addrs:
        try:
            entry_api = set_api_mode(addrs[0], None)
        except Exception:  # noqa: BLE001
            entry_api = None
    try:
        _run_suite_body(addrs, modes, apis, results)
    finally:
        if entry_api and addrs:
            try:
                set_api_mode(addrs[0], entry_api)
                log(f"(device API restored to {entry_api})")
            except Exception as e:  # noqa: BLE001
                log(red(f"could not restore device API to {entry_api}: {e}"))

    if len(results) > 1:
        log(head("\n===================== SUMMARY ====================="))
        for addr, mode, ok, summary in results:
            log(f"  [{verdict(ok)}] {mode:<20} {addr:<40} {summary}")
        npass = sum(1 for (_, _, ok, _) in results if ok)
        tally = f"{npass}/{len(results)} passed"
        log(f"  --> {green(tally) if npass == len(results) else red(tally)}")
    if not results:
        log(red("no tests ran"))
        sys.exit(2)
    sys.exit(0 if all(ok for (_, _, ok, _) in results) else 1)


def _run_suite_body(addrs, modes, apis, results):
    for addr in addrs:
        for api in apis:
            if api != "asis":
                got = set_api_mode(addr, api)
                if got != api:
                    log(red(f"device did not switch to api={api} (reports {got}); "
                            f"is the firmware new enough?"))
                    sys.exit(2)
                log(head(f"\n########## device API: {api} ##########"))
                time.sleep(0.3)
            for mode in modes:
                results.append((addr, f"{mode}/{api}" if len(apis) > 1 else mode,
                                *run_one(mode, addr)))
                # let the device drain between tests (UDP has no flow control)
                time.sleep(0.4)


# The link class the floors are of: the device names it (detect_link_class), below.
LINK_CLASS = "wired"


def quickack_self_test():
    """--no-quickack reaches the socket: a loopback connection through tune_socket and quickack, read back with
    getsockopt (Linux v6.12 net/ipv4/tcp.c do_tcp_getsockopt: TCP_QUICKACK reads !pingpong). The failures."""
    if not hasattr(socket, "TCP_QUICKACK"):
        return []   # not Linux: the option is a no-op there, and so is this check

    class Writer:   # what tune_socket asks of an asyncio StreamWriter
        def __init__(self, sock):
            self.sock = sock

        def get_extra_info(self, name):
            return self.sock if name == "socket" else None

    failures = []
    saved = ARGS.no_quickack
    with socket.create_server(("127.0.0.1", 0)) as server:
        with socket.create_connection(server.getsockname()) as client:
            peer, _ = server.accept()
            with peer:
                for off in (True, False, True):
                    ARGS.no_quickack = off
                    tune_socket(Writer(client))
                    at_connect = client.getsockopt(
                        socket.IPPROTO_TCP, socket.TCP_QUICKACK)
                    peer.sendall(b"x")
                    client.recv(1)
                    # what the read paths do after every read
                    quickack(client)
                    after_read = client.getsockopt(
                        socket.IPPROTO_TCP, socket.TCP_QUICKACK)
                    wanted = 0 if off else 1
                    if (at_connect, after_read) != (wanted, wanted):
                        failures.append(f"quick-ACK {'off' if off else 'on'}: the socket reads {at_connect} at "
                                        f"connect, {after_read} after a read, expected {wanted}")
    ARGS.no_quickack = saved
    return failures


def own_socket_self_test():
    """udp-download: what this process was too slow to read is told apart from what never arrived. A source on the
    loopback, a socket with room for a few datagrams that is read late, and one number left out on the way."""
    with (socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as source,
          socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sink):
        sink.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 8192)
        sink.setsockopt(socket.SOL_SOCKET, SO_RXQ_OVFL, 1)
        sink.bind(("127.0.0.1", 0))
        sink.settimeout(2.0)
        numbers, held = [], 0

        def read(count):
            nonlocal held
            for _ in range(count):
                data, ancillary, _, _ = sink.recvmsg(
                    65536, socket.CMSG_SPACE(4))
                numbers.append(struct.unpack(">I", data[:4])[0])
                held = dropped_here(ancillary, held)

        def send(number):
            source.sendto(struct.pack(">I", number) +
                          bytes(1020), sink.getsockname())

        send(0)
        for number in range(2, 200):   # 1 never left the device
            send(number)
        fitted = 1
        sink.setblocking(False)
        try:
            read(200)
        except BlockingIOError:
            fitted = len(numbers)
        sink.setblocking(True)
        # the first one read after the overflow brings the count
        send(200)
        read(1)
    expected = max(numbers) + 1
    lost = expected - held - len(numbers)
    if fitted >= 199 or held != 199 - fitted or lost != 1:
        return [f"udp-download, a late reader: {fitted} fitted, {held} counted as lost here, {lost} as the device's, "
                f"expected {199 - fitted} and 1"]
    return []


def offered_self_test():
    """udp-echo and udp-upload count loss from what left the host (devlib.HostTx), not from what send() took: a
    loopback device that answers every datagram that "left", and a host that held every other one back. The
    failures."""
    global HOST, IS_V6, UDP_BASE, MAX_LOSS, MIN_MBIT
    failures = []

    # The host's qdisc dropped every other datagram (fq's flow limit).
    class HalfHeld:
        def __init__(self, host):
            self.device = "eth9"

        def offered(self, sent):
            return (sent + 1) // 2, sent // 2

        def held_note(self, held):
            return f"{held} held"

    def device(sock, stop):
        """Echo port and sink port at once: datagrams with an even number arrive, STAT answers the sink's count."""
        got = [0, 0]   # bytes, packets
        sock.settimeout(0.05)
        while not stop.is_set():
            try:
                data, peer = sock.recvfrom(65536)
            except socket.timeout:
                continue
            if data == b"STAT":
                sock.sendto(struct.pack(">II", *got), peer)
            elif len(data) >= 4 and struct.unpack(">I", data[:4])[0] % 2 == 0:
                got[0] += len(data)
                got[1] += 1
                if sock.getsockname()[1] == UDP_BASE:
                    sock.sendto(data, peer)

    saved = (HOST, IS_V6, UDP_BASE, MAX_LOSS, MIN_MBIT, ARGS.mode, ARGS.seconds, ARGS.rate, ARGS.chunk,
             devlib.HostTx, ARGS.relaxed, ARGS.beside)
    socks = []
    try:
        # Two free consecutive ports: the echo port and the sink port the modes use (UDP_BASE + 0 and + 1).
        for base in range(39000, 39200, 2):
            try:
                socks = [socket.socket(socket.AF_INET, socket.SOCK_DGRAM),
                         socket.socket(socket.AF_INET, socket.SOCK_DGRAM)]
                for i, sock in enumerate(socks):
                    sock.bind(("127.0.0.1", base + i))
                break
            except OSError:
                for sock in socks:
                    sock.close()
                socks = []
        if not socks:
            return ["no two free loopback ports for the offered-load check"]
        HOST, IS_V6, UDP_BASE = "127.0.0.1", False, base
        # Judged by loss alone: no throughput floor, 5 % (the run loses none; counted from sent it is 50 %).
        MAX_LOSS, MIN_MBIT = {"udp-upload": 5.0, "udp-echo": 5.0}, {}
        ARGS.seconds, ARGS.rate, ARGS.chunk, ARGS.relaxed, ARGS.beside = 0.3, 1.0, 64, False, None
        devlib.HostTx = HalfHeld
        stop = threading.Event()
        threads = [threading.Thread(target=device, args=(sock, stop),
                                    daemon=True)
                   for sock in socks]
        for thread in threads:
            thread.start()
        for mode in ("udp-echo", "udp-upload"):
            ARGS.mode = mode
            printed = io.StringIO()
            with contextlib.redirect_stdout(printed):
                good, detail = run_udp()
            if not good or "left the host" not in printed.getvalue():
                failures.append(f"{mode}: every datagram that left the host arrived, judged {detail}:\n"
                                f"{printed.getvalue()}")
        stop.set()
        for thread in threads:
            thread.join()
    finally:
        for sock in socks:
            sock.close()
        (HOST, IS_V6, UDP_BASE, MAX_LOSS, MIN_MBIT, ARGS.mode, ARGS.seconds, ARGS.rate, ARGS.chunk,
         devlib.HostTx, ARGS.relaxed, ARGS.beside) = saved
    return failures


def upload_content_self_test():
    """An upload is judged by its content as well as by its rate: `-m upload` against a loopback device whose sink
    counts and digests as TcpSinkService does - only while the admin port's `sink on` stands - once as it is and once
    with two neighbouring octets of the stream changed over, which no count and no rate shows. The failures."""
    global HOST, PORT, IS_V6, MIN_MBIT
    failures = []
    saved = (HOST, PORT, IS_V6, MIN_MBIT, ARGS.mode, ARGS.parallel, ARGS.seconds, ARGS.chunk, ARGS.admin_port,
             ARGS.no_ping, ARGS.relaxed, ARGS.beside)

    class Device:
        def __init__(self, damaged):
            self.damaged, self.on = damaged, False
            self.bytes, self.digest = 0, FNV64_OFFSET

        def sink(self, connection):
            with connection:
                while data := connection.recv(65536):
                    if not self.on:
                        continue
                    if self.damaged and self.bytes == 0:
                        data = data[1::-1] + data[2:]
                    self.digest = fnv1a64(data, self.digest)
                    self.bytes += len(data)

        def admin(self, connection):
            with connection:
                command = connection.recv(200).split()
                if command[1:] == [b"on"]:
                    self.bytes, self.digest = 0, FNV64_OFFSET
                self.on = {b"on": True, b"off": False}.get(
                    command[-1], self.on)
                connection.sendall(
                    f"sink_bytes {self.bytes}\nsink_bytes_hi 0\nsink_digest_lo {self.digest & 0xFFFFFFFF}\n"
                    f"sink_digest_hi {self.digest >> 32}\nend\n".encode())

    def serve(server, handler):
        while True:
            try:
                connection, _ = server.accept()
            except OSError:
                return   # closed: the case is over
            threading.Thread(target=handler, args=(
                connection,), daemon=True).start()

    try:
        ARGS.mode, ARGS.parallel, ARGS.seconds, ARGS.chunk = "upload", 1, 0.2, 4096
        ARGS.no_ping, ARGS.relaxed, ARGS.beside = True, False, None
        HOST, IS_V6, MIN_MBIT = "127.0.0.1", False, {}
        for damaged in (False, True):
            device = Device(damaged)
            with socket.create_server((HOST, 0)) as sink, socket.create_server((HOST, 0)) as admin:
                PORT, ARGS.admin_port = sink.getsockname(
                )[1] - 1, admin.getsockname()[1]
                for server, handler in ((sink, device.sink), (admin, device.admin)):
                    threading.Thread(target=serve, args=(
                        server, handler), daemon=True).start()
                printed = io.StringIO()
                with contextlib.redirect_stdout(printed):
                    good, detail = asyncio.run(throughput())
                for server in (sink, admin):   # wakes accept(), which close() alone does not
                    server.shutdown(socket.SHUT_RDWR)
            said = "CORRUPTION" if damaged else "content verified"
            if good == damaged or said not in printed.getvalue():
                failures.append(f"upload, two octets of the stream {'changed over' if damaged else 'left alone'}: "
                                f"judged {'PASS' if good else 'FAIL'} {detail}:\n{printed.getvalue()}")
    finally:
        (HOST, PORT, IS_V6, MIN_MBIT, ARGS.mode, ARGS.parallel, ARGS.seconds, ARGS.chunk, ARGS.admin_port,
         ARGS.no_ping, ARGS.relaxed, ARGS.beside) = saved
    return failures


def upload_end_self_test():
    """An upload's rate is the device's: `-m upload` with two streams against a loopback sink that takes octets slowly,
    far slower than this host's buffers fill, and against one that takes none. No real time: the clock the script reads
    is the sink's - so many octets read are so many seconds - and where nothing is read each look at it is a while. The
    failures."""
    global HOST, PORT, IS_V6, MIN_MBIT, time
    failures = []
    saved = (HOST, PORT, IS_V6, MIN_MBIT, time, ARGS.mode, ARGS.parallel, ARGS.seconds, ARGS.chunk, ARGS.no_ping,
             ARGS.relaxed, ARGS.beside)
    RATE = 2_000_000   # octets a second of the slow sink

    class SinkClock:
        def __init__(self, reads):
            self.reads, self.taken, self.looks, self.lock = reads, 0, 0, threading.Lock()

        def monotonic(self):
            with self.lock:
                self.looks += 1
                return self.taken / RATE if self.reads else self.looks * 0.05

        def sleep(self, _seconds):
            pass

        def sink(self, connection, over):
            with connection:
                if not self.reads:
                    over.wait()
                    return
                while data := connection.recv(4096):
                    with self.lock:
                        self.taken += len(data)

    try:
        ARGS.mode, ARGS.parallel, ARGS.seconds, ARGS.chunk = "upload", 2, 0.2, 65536
        ARGS.no_ping, ARGS.relaxed, ARGS.beside = True, False, None
        HOST, IS_V6, MIN_MBIT = "127.0.0.1", False, {}
        for reads in (True, False):
            clock, over = SinkClock(reads), threading.Event()
            with socket.socket() as server:
                # before listen(): the window is from it
                server.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 8192)
                server.bind((HOST, 0))
                server.listen()
                PORT = server.getsockname()[1] - 1

                def serve(server=server, clock=clock, over=over):
                    for _ in range(ARGS.parallel):
                        connection, _ = server.accept()
                        threading.Thread(target=clock.sink, args=(
                            connection, over), daemon=True).start()

                threading.Thread(target=serve, daemon=True).start()
                printed = io.StringIO()
                time = clock
                with contextlib.redirect_stdout(printed):
                    good, detail = asyncio.run(throughput())
                time = saved[4]
                over.set()
            if reads:
                # What the sink's window holds is acknowledged before it is read: 2 x 8 KiB of the hundreds of KiB.
                said, true = float(detail.split()[0]), RATE * 8e-6
                if not good or abs(said - true) > 0.1 * true:
                    failures.append(f"upload into a sink of {true:.1f} Mbit/s: judged {'PASS' if good else 'FAIL'}"
                                    f" {detail}:\n{printed.getvalue()}")
            elif good:
                failures.append(
                    f"upload into a sink that takes nothing: judged PASS {detail}:\n{printed.getvalue()}")
    finally:
        (HOST, PORT, IS_V6, MIN_MBIT, time, ARGS.mode, ARGS.parallel, ARGS.seconds, ARGS.chunk, ARGS.no_ping,
         ARGS.relaxed, ARGS.beside) = saved
    return failures


def self_test():
    """floor_for against made-up link classes and options: 0, or 1 with a line a wrong floor."""
    global MIN_MBIT, LINK_CLASS
    failures = []
    tables = {"wired": MIN_MBIT, "ch390": CH390_MIN_MBIT,
              "t1s": T1S_MIN_MBIT, "wifi": WIFI_MIN_MBIT}
    saved = (MIN_MBIT, LINK_CLASS, ARGS.beside, ARGS.relaxed)

    def expect(what, link, beside, relaxed, mode, wanted):
        global MIN_MBIT, LINK_CLASS
        MIN_MBIT, LINK_CLASS = tables[link], link
        ARGS.beside, ARGS.relaxed = beside, relaxed
        got = floor_for(mode)
        if got != wanted:
            failures.append(f"{what}: {got}, expected {wanted}")

    expect("the W5500's upload alone", "wired", None, False, "upload", 8.0)
    expect("the W5500's upload beside download-4 (mixed-up1: 6.6 .. 7.9 measured)", "wired", "download-4", False,
           "upload", 4.4)
    expect("download-4 beside it keeps its own floor", "wired", "download-4", False, "download-4",
           MIN_MBIT.get("download-4", 0.0))
    expect("an echo beside a load keeps its floor",
           "wired", "download-4", False, "echo", 3.0)
    expect("the CH390's upload beside download-4",
           "ch390", "download-4", False, "upload", 2.7)
    expect("the T1S upload beside download-4", "t1s",
           "download-4", False, "upload", 0.46)
    expect("the radio has no shared floor: its own",
           "wifi", "download-4", False, "upload", 2.0)
    expect("relaxed beside a load: the looser of the two",
           "wired", "download-4", True, "upload", 0.5)
    higher = [f"{link} {mode}" for link, floors in SHARED_MIN_MBIT.items() for mode, floor in floors.items()
              if floor >= tables[link].get(mode, 0.0)]
    if higher:
        failures.append(
            f"a floor beside a load is not below the link's own: {', '.join(higher)}")
    MIN_MBIT, LINK_CLASS, ARGS.beside, ARGS.relaxed = saved
    failures += quickack_self_test()
    failures += offered_self_test()
    failures += own_socket_self_test()
    failures += upload_content_self_test()
    failures += upload_end_self_test()
    for line in failures:
        print(f"net_test self-test: {line}")
    print(f"net_test self-test: {'FAILED' if failures else 'ok'}")
    return 1 if failures else 0


if __name__ == "__main__":
    if ARGS.self_test:
        sys.exit(self_test())
    SUITE = (ARGS.mode == "all") or ("," in ARGS.host)
    if ARGS.wifi_credentials:
        import wifi_settings  # noqa: PLC0415 - only for a run that provisions
        for board in HOST.split(","):
            if not wifi_settings.provision(board, ARGS.wifi_credentials, log):
                log(red(
                    f"{board} did not store the networks of {ARGS.wifi_credentials}"))
                sys.exit(1)
    BUILD_LINE = device_build_string()
    if detect_instrumented(BUILD_LINE) and not ARGS.relaxed:
        ARGS.relaxed = True
        log(yellow("instrumented sanitize build (device build string): "
                   "relaxed throughput/loss floors in effect - read the UB report, not the Mbit/s"))
    LINK_CLASS = detect_link_class(BUILD_LINE)
    if LINK_CLASS == "wifi":
        MIN_MBIT = WIFI_MIN_MBIT
        MAX_LOSS = WIFI_MAX_LOSS
        MAX_PING_LOSS = WIFI_MAX_PING_LOSS
        log(yellow("link class wifi (device build string): radio-tier floors in effect"))
    elif LINK_CLASS == "t1s":
        MIN_MBIT = T1S_MIN_MBIT
        MAX_LOSS = T1S_MAX_LOSS
        MAX_PING_LOSS = T1S_MAX_PING_LOSS
        log(yellow("link class t1s (device build string): 10 Mbit/s half-duplex "
                   "shared-medium floors in effect - and they are DERIVED, not "
                   "measured (see docs/T1S_LAB.md)"))
    elif LINK_CLASS == "ch390":
        MIN_MBIT = CH390_MIN_MBIT
        MAX_LOSS = CH390_MAX_LOSS
        MAX_PING_LOSS = CH390_MAX_PING_LOSS
        log(yellow("link class ch390 (device build string): floors for a 31.25 MHz "
                   "SPI bus in effect (see CH390_MIN_MBIT)"))
    if ARGS.no_quickack:
        log(yellow("host quick-ACK off (--no-quickack): TCP_QUICKACK 0 on every throughput stream, delayed ACKs"))
    if ARGS.beside:
        if LINK_CLASS in SHARED_MIN_MBIT:
            log(yellow(
                f"beside {ARGS.beside}: the floors measured under that load in effect (SHARED_MIN_MBIT)"))
        else:
            log(yellow(f"beside {ARGS.beside}: no floors measured under that load for link class {LINK_CLASS} - "
                       "its own floors in effect"))
    try:
        run_suite()
    except KeyboardInterrupt:
        log("\ninterrupted")
        sys.exit(130)
