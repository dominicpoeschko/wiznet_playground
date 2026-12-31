# Composable features: the third API pass

Status: **implemented** (2026-08-28, same day it was proposed - the sections
below are kept as the design rationale; the "backlog" section at the end
records what else landed with it and what was deliberately left). The two
earlier usability passes (`docs/TODO.md` 00000u, 00000y) each started from a
consumer-side review of `main.cpp`; this one starts from the same place and
asks a narrower question: **what does adding one feature to a device cost,
and how much of that cost is bookkeeping?**

What shipped, in one paragraph: `ServiceGroup` (kvasir_devices,
`Net/ServiceGroup.hpp`, host-tested and mutation-verified) - a tuple of
references over which the pump order, the ready gate (`Pump::always` as a
declaration on the service), the link-loss resets (`reset_on_link_loss`) and
the admin handler list all derive from one list; `main.cpp` is rewritten on
top of it for all three backends, and `examples/echo_node.cpp` is the
minimal application shape, compiled and RUN by the host checks. The five
mode-taking services hold a `FunctionRef<ApiMode()>` and speak the canonical
`service(Tick const&)`; the remaining `service(now)` components stay on the
accepted transitional shape and can migrate one at a time.

## What one feature costs today

`main.cpp` is deliberately a wiring diagram, and the pieces compose well below
it (services own sockets, `LinkEpoch` decentralised the reset list, `command()`
handlers self-register by being listed). What remains is that a single feature
touches up to **four** places, and three of the four fail silently when
forgotten:

| place | forgotten means | precedent |
|---|---|---|
| the `#include` + construction | a compile error - fine | |
| the pump call in the loop | a service that **exists and never runs**. | the wired DHCP servers "reported `running` and never bound" - the deaf-server bug the comment in `main.cpp` still warns about |
| the `admin.service(now, ...)` handler list | a command that answers `unknown command` on one build and works on another | `linkState` is listed on t1s only, `roleCommand` on wifi only - correct today, hand-maintained |
| the right *side* of the `ready()` branch | a recovery service that only runs while the thing it recovers from is absent | `reboot`, `provision`, `linkState` each carry a comment explaining why they are pumped outside; the knowledge lives in comments, not in the type |

Two further frictions, measured by grep rather than by bug:

* **Five service signatures.** Across the 21 components: `service()`,
  `service(now)`, `service(mode)`, `service(mode, now)`, `service(Eth&)`.
  The loop in `main.cpp` is the only place that knows which service takes
  what, which is exactly the kind of knowledge that belongs in the type.
* **14 `#ifdef` blocks** in `main.cpp`, because a backend feature currently
  spreads over include + construction + pump + handler list rather than
  being one unit.

## Why not classic mixins

"Mixins" in the CRTP sense - `Node<Eth, WithTelemetry, WithPortal>`, features
inherited into one object - is the wrong tool for this tree, for reasons the
tree has already paid to learn:

* Services are **peers with their own state and their own sockets**, not
  aspects of one object. The 00000y pass moved things *out* of god objects
  (main.cpp) into components; folding them back into a variadic `Node` would
  reverse it.
* Construction arguments are the point, not a nuisance. `Telemetry` takes ADC
  channels, `ApServices` takes a lease-pool config, every TCP service takes a
  port *of a chosen class*. A mixin list pushes those into some config
  aggregate and the explicitness - which caught the `service`-vs-`bulk`
  arena reservation mistakes - degrades.
* `Node` earns its keep by being invariant: the boot order it encodes was
  wrong at least once in every application that hand-rolled it. Making Node
  variadic makes the invariant conditional.

What the goal actually is: **keep construction explicit, make everything
after construction derivable from one list.**

## The proposal

Three small pieces, all additive, all in the library beside `Node.hpp`.

### 1. One canonical signature: `service(Tick const&)`

The `Tick` the node already returns carries `now`; the four other shapes are
each a missing dependency in disguise:

* `service(mode)` / `service(mode, now)`: `ApiMode` is a dependency like any
  other - the echo services should hold `ApiCommand const&` (or a
  `FunctionRef<ApiMode()>`) from construction, the way `ControlService`
  already holds `eth`. Passing it per-call is why the loop knows about it.
* `service(Eth&)`: `NetMetrics` should hold the reference it is constructed
  near.
* `service()`: takes the tick and ignores it.

The library components keep their `now` parameters (that is how the host
tests inject time); `Tick` construction in a test is one line. Migration is
mechanical and per-service; both shapes can coexist during it (see 3).

### 2. The pump placement becomes a declaration

```cpp
enum class Pump : std::uint8_t {
    when_ready,   // the default: only while the link is up and addressed
    always        // recovery services: reboot, provision fallback, the PLCA
                  // apply - things whose reply already went out, or whose job
                  // is to run precisely when the link is broken
};
```

A service that must run link-down says so in its own header:

```cpp
class RebootCommand {
public:
    static constexpr auto pump = Kvasir::Net::Pump::always;
    ...
```

which moves the "pumped OUTSIDE the ready() branch, see the comment" rule
from three comments in `main.cpp` into the three types that need it. A
service that says nothing gets `when_ready`.

### 3. `ServiceGroup`: the one list

A tuple of **references** - construction, and therefore ordering and
`#ifdef`s and constructor arguments, stay in `main()` exactly as they are:

```cpp
template<typename Eth, typename... Services>
class ServiceGroup {
public:
    explicit ServiceGroup(Node<Eth>& node, Services&... services);

    // One pass: node.poll(), then every service in DECLARATION ORDER -
    // the tuple order is the pump order, visible at the call site.
    Tick<typename Eth::Clock> poll() {
        auto const tick = node_.poll();
        for_each(services_, [&](auto& s) {
            if(tick.ready || pump_of<decltype(s)> == Pump::always) {
                call_service(s, tick);   // concept-dispatched; both the
                                         // canonical and the legacy shapes
                                         // accepted during migration
            }
        });
        return tick;
    }

    // The admin server's handler list, derived from the SAME list: every
    // member satisfying CommandHandler, in the same order. Adding a service
    // to the group is what registers its command - the third bookkeeping
    // site disappears rather than being maintained.
    void serve_admin(auto& admin, auto now);

private:
    Node<Eth>&               node_;
    std::tuple<Services&...> services_;
};
```

Every member must satisfy the (tiny) service concept - a typo or a
non-service in the list is a `static_assert` naming the type, not a silently
never-pumped object. `main()` becomes:

```cpp
Kvasir::Net::ServiceGroup group{node,
    addresses, slook,
#ifdef USE_CYW43
    apServices, portal, captiveDns, provision,
#endif
    echo, sink, source, udpEcho, udpSink, udpSource, control,
    serviceStates, diagnostics, reboot,
#ifdef USE_LAN8650
    linkState,
#endif
    led, telemetry};

while(true) {
    auto const tick = group.poll();
    group.serve_admin(admin, tick.now);
    StackProtector::turn();
}
```

One `#ifdef` per backend in the list instead of one per site; the pump list,
the ready-gating and the handler list cannot disagree because they are the
same list.

### 4. Bundles: features made of features (the actual "mixin" ask)

Once every component speaks `service(Tick const&)` (+ optional `command`,
`pump`), a *bundle* is just a component made of components - no framework:

```cpp
// The six-port throughput battery every test build of this firmware carries.
template<typename Eth>
class ThroughputSuite {
public:
    ThroughputSuite(Node<Eth>& node, ApiCommand const& api, Ports ports);
    void service(Tick const& tick);                   // pumps its members
    bool command(CommandLine const&, Writer&);        // forwards (sink digest)
private:
    TcpEchoService<...> echo_; ...
};
```

Candidate bundles, straight from what the three `main.cpp` variants repeat:
`ThroughputSuite` (echo/sink/source x tcp/udp), `AdminSuite` (admin server +
metrics + status + fault + reboot + services), `ApSuite` (already exists as
`ApServices` - the pattern works), `PortalSuite` (portal + captive DNS +
provision fallback). A second application then composes at the bundle level
and reaches for individual services only where it differs.

## What deliberately stays as it is

* **Construction and its arguments.** The wiring diagram property of
  `main.cpp` is the feature; the proposal removes repetition, not
  visibility.
* **Pump order.** Tuple order is declaration order; nothing reorders behind
  the list.
* **The `command()` convention and `LineCommandServer`** - unchanged;
  `serve_admin` just derives the list.
* **`Node`** - unchanged. The group holds it; it does not absorb the group.

## Costs and risks, honestly

* **Dispatch is compile-time only** - and this claim was WRONG as first
  written, in exactly the way the caveat warned: `std::apply` at -Os stayed
  outlined and cost a measured 1 Mbit/s of T1S download (7.8 -> 6.8) until
  poll() was rewritten as a direct index_sequence fold with
  `[[clang::always_inline]]`. Ruled out as layout by sweeping both .bss and
  .text padding. See ServiceGroup.md - "zero-cost" is a measurement, not a
  property.
* **Template error surface.** A wrong list member must fail with the
  concept's `static_assert`, not a 40-line tuple backtrace; the concept
  checks belong on the constructor, tested by compiling three known-bad
  groups on the host (the `validate_config` precedent from 00000y G).
* **Migration touches every service signature** (mechanical, per-service,
  legacy shapes accepted during the transition) and all three `main.cpp`
  variants. The host-test cost is one new `test_service_group` (dispatch,
  ready-gating, `Pump::always`, admin derivation - each mutation-verified)
  plus the existing suites, which already assert on every service's runtime
  behaviour from outside.

## Open decisions (the ones worth deciding before code)

1. **`ApiMode` plumbing**: `ApiCommand const&` at construction (simplest,
   couples test services to the admin component) vs a
   `FunctionRef<ApiMode()>` (decoupled, one more indirection in the hot
   echo path - needs the A/B). Leaning: `FunctionRef`, measured.
2. **Should `serve_admin` exist, or should the admin server itself take the
   group** (`admin.service(now, group)`)? The latter keeps one call site
   but gives `LineCommandServer` knowledge of groups. Leaning: `serve_admin`
   - the server stays dumb.
3. **Where bundles live**: app (`src/services/`) or library. `ThroughputSuite`
   is test-battery-specific - app. `AdminSuite` is what every device wants -
   library, beside `Node`.


---

# The rest of the usability backlog (all landed 2026-08-28 unless noted)

Follow-ups from the same consumer-side review, each grounded in a recorded
failure or a measured repetition. Status inline.

1. **TCP listeners report through BindReporter** - DONE. `Port::listen()`
   reports failure/recovery once per transition through the same hook as a
   UDP bind (`BindEvent` gained `proto`, and moved next to `BindFailure` in
   NetTraits.hpp). A full listener table is a log line now, not an
   unexplained connection refused.
2. **Config members that compile and do nothing are build errors** - DONE.
   `validate_config` rejects `dhcpServerControl`/`metrics`/`faultInjection`
   in the Config (they live in the Traits; the dhcpServerControl mistake
   cost a flash cycle), and the non-TC6 drivers reject `Config::tc6Link`.
   Verified by compiling bad configs on the host.
3. **`pipe(in, out)`** - DONE (Handles.hpp). The zero-copy echo/relay loop,
   packaged; owns the write-view-first acquisition rule that used to live in
   TcpEchoService's comment. Mutation-verified: reversing the order inside
   pipe loses received-but-unforwarded bytes and the test goes red.
4. **The admin `end` terminator is the server's** - DONE. LineCommandServer
   appends it after any non-empty reply (the usage line included, which used
   to go out unterminated); twenty hand-written copies deleted from the
   handlers. `TextWriter::kv()` replaces the three-put line assembly -
   LinkCommand is the showcase.
5. **`UdpClient`** - DONE (UdpClient.hpp, `Node::udp_client()`). TcpClient's
   shape for datagrams: resolve by name, ephemeral socket, named failures,
   link-epoch aware. What SNTP and slook each assembled privately.
6. **Services declare their port class** - DONE, as a runtime
   construction-time check (`check_port_class`, Node.hpp) plus a
   `port_class` declaration on WifiPortal, DiagnosticsPage, CaptiveDns and
   ControlService. Compile-time enforcement was REJECTED: the services are
   class templates over their Port type, so their declaration cannot be
   consulted before the port exists to instantiate them with.
7. **Link-loss reset from the one list** - DONE via ServiceGroup's
   `reset_on_link_loss`; AddressWatch, SlookService and ControlService
   dropped their epoch preambles. CaptiveDns keeps its own epoch use - its
   reset is entangled with the AP-mode check that is its safety story.
8. **`examples/echo_node.cpp`** - DONE. Node + one pipe()-echo service +
   ServiceGroup over the test suite's fake TC6 driver, ~60 lines of actual
   application; built and executed by the host checks so it cannot rot.
9. **`Traits::ramBudget`** - DONE. Optional ceiling checked at resolution
   time against `footprint<Traits>()`; all three application traits declare
   one (t1s 128 KiB / wired 160 KiB / wifi 224 KiB against measured
   123112 / 157160 / 221688 B). A ratchet, like the coverage threshold.
10. **A Config must name its Traits** - DONE. The silent DefaultNetTraits
    fallback (8 connections, no arena, two boards failing different tests)
    is a build error; `using Traits = Kvasir::Net::BaseNetTraits;` is the
    explicit way to take the defaults.

Still open from the original proposal, deliberately: bundles
(ThroughputSuite/AdminSuite) - worth doing when a second application
appears, not before.

**2026-08-30: the canonical-signature migration is finished**, and the
carve-out above ("the library components keep their `now` parameter because
that is how the host tests inject time") is withdrawn. It was never true:
the tests' `FuzzClock` *is* the stack's `Clock` (a static `current` that
`advance()` moves), which is why the handles have read `Clock::now()`
themselves all along and tested fine. `ServiceGroup` now accepts exactly one
shape, `service(Tick const&)`, and every pumped component - library and
application - has it; the commands that took a `now` (`connect`, `open`,
`lookup`, `start`) no longer do. What stays on `now` is the stack's own pump
(`service_fast/slow` and what they drive), which produces `Tick::ready`.
The rest of that pass - one `Datagram`, `UdpPort::service()`, `SendResult`,
`ClientFailure`, the renames - is in `docs/NET_API.md`.
