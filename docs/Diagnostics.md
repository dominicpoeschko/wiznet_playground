# The diagnostics page

Every build (`*`, `wifi_*`, `t1s_*`). One web page on TCP **8084** that shows the device's own
counters, live.

## Why it exists

The counters were already reachable — `metrics` on the admin port prints all of them — but
reading them meant a terminal, a socket, and knowing the port number. That is the wrong shape
for the moment a counter is actually wanted: standing next to the board with a phone,
wondering why it is slow, before there is any theory to test.

## It cannot drift from the admin port

That is the whole design, and it is the reason this is thirty lines of routing rather than a
second counter list. `/metrics` calls `NetMetrics::write` — the same function the `metrics`
command calls, walking the same two tables. The page is a *fourth consumer* of those tables,
alongside the admin reply, the log dump and the periodic change report. The header of
`src/services/NetMetrics.hpp` records what happened when there were three hand-written lists
instead: they fell out of step with each other and with the drivers.

A counter added to a driver's `fields()` table therefore appears on this page with no edit
here, documentation included.

## What it serves

| Path | Content type | What it is |
|---|---|---|
| `/` | `text/html` | The page. A flash constant — see below. |
| `/metrics` | `text/plain` | Byte for byte what the `metrics` admin command answers, sentinel included. |
| `/faults` | `text/plain` | `<name>\t<documentation>` for the driver's and the board's health counters, from the same `fields()` tables. |

Anything else is a `404`; anything that is not a `GET` is a `405`. Unlike the captive portal,
this page has no reason to guess what a client meant.

## The colouring rule is not a guess about names

Counters are grouped by prefix, and the `drv.` group is shown first and labelled **faults**.
Every counter in it is a driver health counter, and every one of those is a bounded wait that
fired or a corruption that was caught — the firmware already treats them that way, logging
them at `UC_LOG_C` while the rest go to `UC_LOG_D` (`NetMetrics::ChangeReporter`). So a
non-zero `drv.` counter is red because the firmware says it is a fault, not because its name
happens to contain "error". The `board.` group (`src/services/BoardHealth.hpp`: DMA bus
errors) comes second and is held to the same.

The `/faults` documentation is shown under each name, so `footer_parity 3` reads as *chunk
footer failed its parity* rather than as a number.

## The page is a flash constant

Only the counter text is assembled at run time. A server-rendered table of ~70 counters would
need several kilobytes of `TextWriter` on the stack, on the board with the least headroom;
instead the HTML, CSS and the small polling script are one `string_view` in flash and the
only RAM cost is a 3 KiB body buffer shared by the two text endpoints (never both in flight —
one connection at a time). The script re-fetches `/metrics` every two seconds and re-renders;
`/faults` is fetched once, because it never changes.

Two rules in that script are load-bearing, and both were learned the hard way on
a saturated device. Counters are polled **first**, with the documentation fetch
strictly optional and arriving whenever it arrives — the first version started
the poll in a `finally` on `/faults`, which made the whole page depend on an
optional request, and a stalled one left it reading "connecting…" for ever with
the counters one fetch away. And every fetch carries an `AbortSignal.timeout` —
`fetch` has none of its own, and over a 10 Mbit/s shared wire an unbounded
request does not fail, it hangs, which looks exactly like a crashed page.

If the counter text ever outgrows the buffer, the sentinel still goes out — it is written into
the `TextWriter`'s reserved tail — and `diag` on the admin port reports the truncation count.
A diagnostics page that quietly loses its last counter is worse than one that admits it.

## Port 8084, on every backend

Its own port rather than 80, because the radio build already serves the provisioning portal
there, and a service whose address depends on which firmware is loaded is a service nobody can
find. Adding it cost a listener slot in all three traits structs — 5 for wired and T1S, 6 for
the radio. `TcpEngine::listen()` returns false when its table is full and every service
discards that return, so a table one short does not fail loudly: the service simply never
listens, and the only symptom is a connection refused that nothing in the device's own
reporting explains. See the note in `WifiNetTraits`.

## From the admin port

```
$ printf 'diag\n' | nc <device> 8083
port 8084
requests 12
truncated 0
end
```

`requests` counts `/metrics` fetches, so it also says whether anyone is watching.

## Known duplication

`DiagnosticsPage` is shaped like `WifiPortal`, which is shaped like `LineCommandServer`: one
connection at a time from a `Port`, an idle deadline, a reply assembled into a `TextWriter`
and drained across poll passes. That is now the third copy of that scaffold in this tree. It
was not factored out here because `WifiPortal` is hardware-verified provisioning code and the
radio board was not on the bench to re-verify a port of it. Do that when it is.

## See also

* [WifiPortal.md](WifiPortal.md) — the other HTTP service, and the one this is shaped after.
* [TESTING.md](TESTING.md) — the suite catalogue.
