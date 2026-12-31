#pragma once
// One web page that shows the device's own counters, on every backend.
//
// The counters were already reachable - `metrics` on the admin port prints all
// of them - but reading them meant a terminal, a socket and knowing the port.
// This is the same numbers for someone holding a phone, which is when a
// counter is actually wanted: standing next to the board, wondering why it is
// slow, before there is any theory to test.
//
// IT CANNOT DRIFT FROM THE ADMIN PORT, and that is the whole design.
// `/metrics` calls `NetMetrics::write` - the same function the `metrics`
// command calls, walking the same two tables - so the page is a fourth
// consumer of those tables rather than a fourth hand-written list. See the
// header of NetMetrics.hpp for what happened when there were three lists.
//
// SHAPED LIKE WifiPortal, deliberately, which is in turn shaped like
// LineCommandServer: one connection at a time taken from a Port, an idle
// deadline, a reply assembled into a TextWriter and drained across poll
// passes. That is the third copy of that scaffold in this tree and the
// duplication is real - it is not factored out here because WifiPortal is
// hardware-verified provisioning code and the radio board is not on the bench
// to re-verify a port of it. Do that when it is.
//
// THE PAGE ITSELF IS A FLASH CONSTANT. Only the counter text is assembled at
// run time, which keeps the RAM cost to one small buffer instead of the
// several kilobytes a server-rendered table would need on the board with the
// least headroom. The page fetches and renders; the device only ever emits the
// same plain text the admin port does.
//
// UNAUTHENTICATED, like the admin port it mirrors. It exposes counters, not
// controls - there is no way to change anything from here - but it still says
// how much traffic a device has seen and how often it failed. Same rule as the
// rest of this image: fine on a bench, not on anything that leaves one.

#include "NetMetrics.hpp"

#include <algorithm>
#include <array>
#include <chrono>
#include <cstddef>
#include <cstdint>
#include <kvasir/Net/CounterFields.hpp>
#include <kvasir/Net/HttpText.hpp>
#include <kvasir/Net/Node.hpp>
#include <kvasir/Net/TextWriter.hpp>
#include <span>
#include <string_view>

template<typename Port, typename Eth>
class DiagnosticsPage {
public:
    using Clock      = typename Port::Clock;
    using Stream     = typename Port::Stream;
    using time_point = typename Clock::time_point;

    // Headers, not the request. A browser sends a kilobyte of Accept-* and
    // User-Agent before anything else, so sizing this for `GET /metrics` is
    // how a page ends up working from curl and not from a phone - the same
    // trap WifiPortal documents.
    static constexpr std::size_t requestSize = 1024;

    // The buffer for GENERATED text only - `/metrics` and `/faults`. The page
    // itself never touches it; see `body_view_`.
    //
    // That distinction is not tidiness, it is the bug this class shipped with.
    // The page was copied through this buffer, the buffer was sized for the
    // counter table, and the page is larger than it - so `TextWriter` clamped
    // it at Capacity, `Content-Length` was set from the clamped size, and the
    // reply was a completely valid 200 containing a script that stopped
    // halfway through a string literal. Nothing failed. The page just sat
    // there saying "connecting..." because the code that would have replaced
    // that text had been cut off the end of itself.
    //
    // As long as the longest text there is to generate: the counter table with every value at ten digits
    // (NetMetrics::MetricsCommand::maxReplyBytes - what the admin port's reply buffer is sized by too), and never
    // under the 3072 octets `/faults` (~1 KiB) has always had. It WAS 3072, "headroom for counters added later":
    // the table then grew to 148 lines and `/metrics` served the first 112 - with its sentinel, counted in
    // `diag`, and no longer the admin port's `metrics`, which is the one thing this page promises. A body that
    // still outgrows it gets its sentinel from the reserved tail while `diag` reports the truncation.
    static constexpr std::size_t bodySize
      = std::max<std::size_t>(3072, NetMetrics::MetricsCommand<Eth>::maxReplyBytes);

    // One small page at a time, never a stream: same reasoning, same
    // declaration as the portal (see WifiPortal::portClass).
    static constexpr auto portClass = Kvasir::Net::PortClass::service;

    DiagnosticsPage(Port                      port,
                    Eth&                      eth,
                    std::chrono::milliseconds idle = std::chrono::seconds{10})
      : port_{port}
      , eth_{eth}
      , idle_{idle} {
        Kvasir::Net::checkPortClass(port_, portClass, "diag");
    }

    // Tick, not now: see Tick.hpp.
    template<typename TickT>
    void service(TickT const& tick) {
        auto const now = tick.now;
        if(!conn_) {
            conn_ = port_.take();
            if(conn_) { begin(now); }
        }
        if(!conn_) { return; }

        if(!conn_.closed() && sent_ < total()) {
            drain();
        } else if(conn_.open() && !answered_) {
            // open(), not established(): see TcpStream::open() for the
            // CloseWait case this is for.
            collect(now);
        }

        if(conn_ && (conn_.closed() || now >= deadline_)) { release(); }
    }

    // `diag` on the admin port. Where the page is, so a test can assert the
    // service exists without speaking HTTP, and so the port is discoverable
    // from the one place that is already known.
    template<typename Writer>
    bool command(Kvasir::Net::CommandLine const& cmd,
                 Writer&                         out) {
        if(!cmd.is("diag")) { return false; }
        out.putMetric("", "port", port_.number());
        out.putMetric("", "requests", requests_);
        out.putMetric("", "truncated", truncations_);
        return true;
    }

    static constexpr std::string_view usage() { return "diag"; }

private:
    using Body = Kvasir::Net::TextWriter<bodySize, 64>;
    using Head = Kvasir::Net::TextWriter<256>;

    static constexpr std::string_view crlf{"\r\n"};

    // ---- the page ----------------------------------------------------------
    //
    // Flash, not RAM. Two fetches: `/metrics` for the numbers and `/faults`
    // for what the driver's counters mean, the second fetched once because it
    // never changes.
    //
    // The colouring rule is not a guess about names. Everything under `drv.`
    // is a driver health counter, and every one of those is a bounded wait
    // that fired or a corruption that was caught - the firmware already treats
    // them that way, logging them at a higher level than the rest
    // (NetMetrics::ChangeReporter). So a non-zero `drv.` counter is red
    // because the firmware says it is, not because its name contains "error".
    // `board.` (BoardHealth.hpp) is held to the same.
    static constexpr std::string_view page{
      R"HTML(<!doctype html><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1">
<title>device counters</title>
<style>
:root{--bg:#fff;--fg:#111;--dim:#666;--line:#e3e3e3;--ok:#0a7d32;--bad:#c1121f;--card:#fafafa}
@media(prefers-color-scheme:dark){:root{--bg:#15171a;--fg:#e8e8e8;--dim:#9aa0a6;--line:#2c3036;--ok:#5dd47f;--bad:#ff6b6b;--card:#1c1f23}}
*{box-sizing:border-box}
body{margin:0;padding:1rem;background:var(--bg);color:var(--fg);
font:14px/1.45 ui-monospace,SFMono-Regular,Menlo,Consolas,monospace}
h1{font-size:1rem;margin:0 0 .25rem}
#meta{color:var(--dim);margin-bottom:1rem}
section{margin-bottom:1.5rem}
h2{font-size:.8rem;text-transform:uppercase;letter-spacing:.08em;color:var(--dim);
margin:0 0 .4rem;border-bottom:1px solid var(--line);padding-bottom:.25rem}
table{width:100%;border-collapse:collapse}
td{padding:.2rem .4rem;border-bottom:1px solid var(--line);vertical-align:top}
td.v{text-align:right;font-variant-numeric:tabular-nums;width:7rem}
tr.zero td{color:var(--dim)}
tr.hit td.v{color:var(--bad);font-weight:700}
tr.hit td.n{font-weight:700}
.doc{color:var(--dim);font-size:.78rem}
#quiet{color:var(--ok)}
#err{color:var(--bad)}
</style>
<h1>device counters</h1>
<div id=meta>connecting&hellip;</div>
<div id=out></div>
<script>
const out=document.getElementById('out'),meta=document.getElementById('meta');
let docs={},groups=['drv','board','net','pool','arena'],
    titles={drv:'faults (driver health)',board:'faults (board health)',
            net:'stack',pool:'packet pool',arena:'tcp arena'};
const esc=s=>s.replace(/[&<>]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;'}[c]));
// Every fetch is bounded. `fetch` has no timeout of its own, and this device
// answers over a 10 Mbit/s shared wire that a test suite can saturate - an
// unbounded fetch there does not fail, it hangs, and a page waiting on one
// looks identical to a page that crashed.
async function text(p,ms=5000){
  const r=await fetch(p,{cache:'no-store',signal:AbortSignal.timeout(ms)});
  if(!r.ok)throw new Error(p+' -> '+r.status);return r.text()}
function parse(t){const m={};for(const line of t.split('\n')){
  if(!line||line==='end')continue;const i=line.indexOf(' ');if(i<0)continue;
  m[line.slice(0,i)]=line.slice(i+1).trim()}return m}
async function tick(){
  try{
    const m=parse(await text('/metrics'));
    let faults=0,html='';
    for(const g of groups){
      const rows=Object.keys(m).filter(k=>k.startsWith(g+'.'));
      if(!rows.length)continue;
      let body='';
      for(const k of rows){
        const v=m[k],n=k.slice(g.length+1),hit=(g==='drv'||g==='board')&&v!=='0';
        if(hit)faults++;
        const d=docs[n]?'<div class=doc>'+esc(docs[n])+'</div>':'';
        body+='<tr class="'+(hit?'hit':(v==='0'?'zero':''))+'"><td class=n>'+
              esc(n)+d+'</td><td class=v>'+esc(v)+'</td></tr>';
      }
      html+='<section><h2>'+titles[g]+'</h2><table>'+body+'</table></section>';
    }
    out.innerHTML=html;
    meta.innerHTML=faults?'<span id=err>'+faults+' fault counter'+(faults>1?'s':'')+
      ' non-zero</span>':'<span id=quiet>all fault counters at zero</span>';
    meta.innerHTML+=' &middot; '+new Date().toLocaleTimeString();
  }catch(e){meta.innerHTML='<span id=err>'+esc(String(e))+'</span>'}
}
// Counters FIRST, documentation whenever it turns up.
//
// These used to be the other way round - the poll was started in a `finally`
// on the /faults fetch - which quietly made the whole page depend on an
// OPTIONAL request. With the device saturated that request stalled, `finally`
// never ran, and the page sat on "connecting..." for ever while the counters
// it exists to show were one fetch away and already available.
tick();
setInterval(tick,2000);
text('/faults').then(t=>{for(const line of t.split('\n')){
  const i=line.indexOf('\t');if(i>0)docs[line.slice(0,i)]=line.slice(i+1)}
  tick()}).catch(()=>{});
</script>
)HTML"};

    void begin(time_point now) {
        deadline_ = now + idle_;
        head_.clear();
        body_.clear();
        bodyView_ = {};
        sent_     = 0;
        used_     = 0;
        answered_ = false;
    }

    [[nodiscard]] std::size_t total() const { return head_.size() + bodyView_.size(); }

    void release() {
        if(conn_ && !conn_.closed()) { conn_.close(); }
        conn_ = Stream{};
    }

    // Head then body as one stream. Two writers because Content-Length is not
    // known until the body is finished, and a close-delimited response would
    // make the page's own polling depend on the connection dying.
    void drain() {
        auto const head = head_.view();
        if(sent_ < head.size()) {
            sent_ += conn_.send(head.substr(sent_));
            if(sent_ < head.size()) { return; }
        }
        auto const at = sent_ - head.size();
        if(at < bodyView_.size()) { sent_ += conn_.send(bodyView_.substr(at)); }
        if(sent_ >= total()) { release(); }
    }

    void collect(time_point now) {
        auto const room = std::span{request_}.subspan(used_);
        if(!room.empty()) { used_ += conn_.receive(std::as_writable_bytes(room)).size(); }

        std::string_view const pending{request_.data(), used_};
        auto const             end = Kvasir::Net::http::headersEnd(pending);
        if(!end) {
            // A client that fills the buffer without finishing its headers
            // gets an answer rather than the idle deadline: ten silent seconds
            // are indistinguishable from a broken device.
            if(used_ >= request_.size()) {
                respondStatus(now, "431 Request Header Fields Too Large");
            }
            return;
        }
        auto const line = Kvasir::Net::http::parseRequestLine(pending);
        if(!line) {
            respondStatus(now, "400 Bad Request");
            return;
        }
        route(now, line->method, Kvasir::Net::http::pathOf(line->target));
    }

    void route(time_point       now,
               std::string_view method,
               std::string_view path) {
        // HEAD is not answered specially: this serves no large body and a
        // browser never sends one here. Everything that is not a GET is told
        // so rather than being redirected, because unlike the captive portal
        // this page has no reason to guess what a client meant.
        if(method != "GET") { return respondStatus(now, "405 Method Not Allowed"); }
        if(path == "/metrics") { return respondMetrics(now); }
        if(path == "/faults") { return respondFaults(now); }
        if(path == "/") { return respondPage(now); }
        respondStatus(now, "404 Not Found");
    }

    // Straight from flash. No copy, no buffer, and therefore no size to keep
    // in step with the page.
    void respondPage(time_point now) {
        bodyView_ = page;
        finish(now, "200 OK", "text/html; charset=utf-8");
    }

    // Byte for byte what the `metrics` admin command answers.
    void respondMetrics(time_point now) {
        ++requests_;
        NetMetrics::write(eth_, body_);
        // The sentinel goes in the reserved tail, so it survives a body that
        // did not fit - the reader keys on it, and a dropped one is a hang
        // rather than a short reply.
        body_.putTrailer("end\n");
        publishBody();
        finish(now, "200 OK", "text/plain; charset=utf-8");
    }

    // `<name>\t<documentation>` for the driver's and the board's health
    // counters, from the same `fields()` tables the counter values come from - so a counter and
    // its explanation cannot disagree, and a new one needs no edit here.
    // Tab-separated because the documentation contains spaces.
    void respondFaults(time_point now) {
        auto const putDoc = [this](std::string_view name, std::string_view doc, std::uint32_t) {
            body_.put(name);
            body_.put("\t");
            body_.put(doc);
            body_.put("\n");
        };
        Kvasir::Net::forEachCounter(eth_.health(), putDoc);
        Kvasir::Net::forEachCounter(boardHealth(), putDoc);
        publishBody();
        finish(now, "200 OK", "text/plain; charset=utf-8");
    }

    void respondStatus(time_point       now,
                       std::string_view status) {
        body_.put(status);
        body_.put("\n");
        publishBody();
        finish(now, status, "text/plain; charset=utf-8");
    }

    // Every generated reply goes through here, so no endpoint can forget to
    // count a body that did not fit.
    void publishBody() {
        if(body_.truncated()) { ++truncations_; }
        bodyView_ = body_.view();
    }

    void putHeader(std::string_view name,
                   std::string_view value) {
        head_.put(name);
        head_.put(": ");
        head_.put(value);
        head_.put(crlf);
    }

    // Header lines end in CRLF, not LF. Most clients tolerate a bare LF and
    // curl does not even mention it, which is exactly why getting it wrong
    // survives every test done by hand.
    void finish(time_point       now,
                std::string_view status,
                std::string_view contentType) {
        head_.clear();
        head_.put("HTTP/1.1 ");
        head_.put(status);
        head_.put(crlf);
        putHeader("Content-Type", contentType);
        head_.put("Content-Length: ");
        head_.putUint(static_cast<std::uint32_t>(bodyView_.size()));
        head_.put(crlf);
        // One request per connection: keep-alive would mean tracking where one
        // request ends and the next begins in the same buffer, and the page
        // polls with a fresh fetch anyway.
        putHeader("Connection", "close");
        // Counters are stale the moment they are sent.
        putHeader("Cache-Control", "no-store");
        head_.put(crlf);

        answered_ = true;
        sent_     = 0;
        // The deadline covers the drain, not just the moment of answering.
        deadline_ = now + idle_;
    }

    Port                      port_;
    Eth&                      eth_;
    std::chrono::milliseconds idle_;
    Stream                    conn_{};
    Head                      head_{};
    Body                      body_{};
    // What `drain` sends: either `body_`'s view or the flash page itself.
    std::string_view              bodyView_;
    std::array<char, requestSize> request_{};
    std::size_t                   used_{0};
    std::size_t                   sent_{0};
    bool                          answered_{false};
    time_point                    deadline_{};
    std::uint32_t                 requests_{0};
    std::uint32_t                 truncations_{0};
};

template<typename Port,
         typename Eth>
DiagnosticsPage(Port,
                Eth&) -> DiagnosticsPage<Port,
                                         Eth>;

template<typename Port,
         typename Eth>
DiagnosticsPage(Port,
                Eth&,
                std::chrono::milliseconds) -> DiagnosticsPage<Port,
                                                              Eth>;
