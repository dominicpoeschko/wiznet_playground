# The socket API, as an application sees it

Start here when writing a service. The per-header pages in
`kvasir_devices/docs/Net/` say how each piece works; this page says what the
pieces have in common, because that is what makes the second service you
write cost less than the first. Implemented 2026-08-30; the proposal it came
from and the seams it closed are in the log (`TODO.md`, entry 000012).

## The nine rules

1. **One pass shape.** Anything pumped has `void service(Tick const&)`.
   `Tick{now, ready, link_changed}` (`Net/Tick.hpp`) is read once per pass by
   `Node::poll()` and handed down. No component takes a `time_point`; a
   component that needs the time reads `tick.now`. (The "host tests inject
   time through `now`" argument for keeping both is withdrawn: the tests'
   `FuzzClock` *is* the stack's `Clock`, and `KvasirFuzz::tick()` builds a
   Tick from it exactly as `Node` does from the real one.)
2. **Commands take no clock.** `connect(name, port)`, `open(name, port)`,
   `lookup(name)`, `start(hostname)`, `send_to(ep, bytes)`. The stack's clock
   is the right one regardless, and every caller that threaded a `now`
   through for these read it once and cached it somewhere.
3. **One name per concept, the same on both protocols.** `node.tcp(p)` hands
   out a `TcpPort`; `node.udp(p)` a `UdpPort`. A port hands out a
   `TcpStream` or a `UdpSocket`. A *port* is what a service owns; a
   *stream/socket* is what it talks through.
4. **Every port has the same lifecycle**: `open()` (idempotent, retried every
   pass, reported once per transition through `BindReporter`), `reset()`,
   `explicit operator bool`, `failure() -> BindFailure`.
5. **Every port has `service(handler)`**, which opens and then visits: the
   TCP one visits each `TcpStream&` (accepting first, closing drained
   half-closes after), the UDP one visits each `Datagram&`. A service written
   with it cannot forget the open, and the host test that proves it fails if
   the open is removed.
6. **One receive type per protocol.** UDP: `Datagram{from, to, data, pkt,
   arrived_ns, truncated}` for both paths - `pkt` engaged on the owning path,
   empty on the copying one where `data` aliases your buffer. TCP:
   `receive(span)` and `receive_view()`; a stream is not a datagram.
7. **Send says why.** UDP `send_to` returns `SendResult` (`queued`,
   `not_open`, `no_packet`, `refused`) and `ok(result)` is the bool. TCP
   `send` returns bytes accepted and `WriteView::commit` takes a count: a
   short write on a stream is a value, not an error.
8. **Two questions, two enums.** A client's `failure()` (`ClientFailure`)
   says whether a connection was ever established; `reason()`
   (`TcpCloseReason`) says how one that was ended. No value appears in both.
9. **Capacity names carry a direction**: `available()`, `send_space()`,
   `receive_space()`. State predicates: `established()`, `open()` (the
   writable side is up - Established *or* CloseWait - which is the predicate
   every server loop wants), `peer_closed()`, `closed()`, `aborted()`.

## The shapes

```cpp
// ---- boot --------------------------------------------------------------
[[KVASIR_NO_DESTROY]] static Node<Eth> node{{.hostname = "board"}, HW::harvestEntropy()};   // the key

TcpEchoService    echo{node.tcp(8080)};                       // TcpPort
UdpEchoService    udpEcho{node.udp(9000)};                    // UdpPort
LineCommandServer admin{node.tcp(8083, PortClass::service)};
ServiceGroup      group{node, echo, udpEcho, ...};
while(true) {
    auto const tick = group.poll();
    if(tick.ready) { group.serve_admin(admin, tick, metrics, status); }
}

// ---- a TCP service -----------------------------------------------------
template<typename TickT>
void service(TickT const&) {
    port_.service([&](auto& conn) { pipe(conn, conn); }, on_connect(port_));
}

// ---- a UDP service: the same shape -------------------------------------
template<typename TickT>
void service(TickT const&) {
    port_.service([&](auto& d) {                 // opens, drains, one handler
        if(d.pkt) { port_->send_to(d.from, std::move(d.pkt)); }   // reply in place
        else      { port_->send_to(d.from, std::span<std::byte const>{d.data}); }
    });
    // copying variant, N-byte stack buffer; d.truncated says it did not fit:
    port_.template service<512>([&](auto& d) { parse(d.data); });
}

// ---- clients -----------------------------------------------------------
auto client = node.tcp_client();                  // TcpClient<Eth>
client.connect("broker.example", 1883, {.want_v6 = true});
client.service(tick);                             // every pass
if(client) { client.stream().send("..."); }
if(client.state() == State::failed) { log(client.failure(), client.reason()); }

auto tele = node.udp_client();
tele.open("collector.example", 9999);
tele.service(tick);
if(tele) { (void)tele.send(payload); }            // SendResult

// ---- the handles -------------------------------------------------------
TcpStream : receive(span) send(span|sv) receive_view() send_view() close() abort()
            established() open() peer_closed() closed() aborted() reason()
            available() send_space() receive_space() set_nodelay() remote_ip() ...
UdpSocket : receive() -> optional<Datagram>           owning
            receive(span) -> optional<Datagram>       copying
            drain(fn) / drain<N>(fn)                  fn(Datagram&)
            allocate(n) allocate_zeroed(n)
            send_to(ep, Packet&&|span|sv) -> SendResult
            local_port() failure()
```

## Where the boundary is

Components pumped by `ServiceGroup` or `HostServices` take a `Tick`. Stack
internals pumped by the driver - `NetStack::service_fast/slow`, `TcpLayer`,
`NeighborCache`, and the address clients under `service_slow` (`DhcpClient`,
`Dhcpv6Client`, `Slaac`, `RouterAdvertiser`) - keep `time_point now`: they
*produce* what `Tick::ready` reports, and a Tick there would be circular.

## What was deliberately not done

- Mixins/bundles (`API_COMPOSITION.md`, "Why not classic mixins").
- `std::expected` (rejected twice before; `-fno-exceptions` and flash).
- `UdpPort::operator->` does not open on demand: a side effect in an accessor.
  `service()` is the path that cannot forget.
- `SendResult::refused` is one value, not four: `Ipv4/Ipv6::send` and the
  ARP/NDP resolve path fold no-route, no-address, staging-full and
  still-resolving into one `false`. Splitting them is an L3 change.
- `LineReader` still reads one line per connection.
