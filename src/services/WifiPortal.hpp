#pragma once
// The WiFi provisioning portal: one web page that lists the access points the
// radio found and takes the one you pick, with its passphrase.
//
// It exists because credentials had nowhere else to come from. They were
// compiled into main.cpp then, and the only way to replace them at runtime was
// `mode sta <ssid> <pass>` on the admin port - which needs you to already be on
// a network. A board carried to a different WiFi had to be reflashed. What it
// joins is not stored: a reboot goes back to the stored network
// (WifiSettings.hpp, `wifi sta`).
//
// SHAPED LIKE LineCommandServer, deliberately: one connection at a time taken
// from a Port, an idle deadline, a reply assembled into a TextWriter and then
// drained across poll passes. That file already solved every one of those
// problems and this is the same problem wearing HTTP. What is different is only
// the framing, and the framing lives in Net/HttpText.hpp so it can be tested on
// a host.
//
// THE PORTAL IS UNAUTHENTICATED, and cannot really be otherwise: a person who
// cannot get on the network yet cannot log in either. In access-point mode that
// is the same exposure as any provisioning device - whoever is in radio range
// and knows the AP passphrase can retarget the board. In station mode it is on
// the LAN alongside the admin port, which has never had authentication either.
// Do not ship this on anything that leaves a bench.

#include <algorithm>
#include <array>
#include <chrono>
#include <cstddef>
#include <cstdint>
#include <kvasir/Net/HttpText.hpp>
#include <kvasir/Net/LineCommandServer.hpp>
#include <kvasir/Net/Node.hpp>
#include <kvasir/Net/TextWriter.hpp>
#include <kvasir/Net/drivers/Cyw43/Cyw43Credentials.hpp>
#include <kvasir/Net/drivers/Cyw43/Cyw43Scan.hpp>
#include <optional>
#include <span>
#include <string_view>
#include <uc_log/uc_log.hpp>

template<typename Port, typename Eth>
class WifiPortal {
public:
    using Clock      = typename Port::Clock;
    using Stream     = typename Port::Stream;
    using time_point = typename Clock::time_point;

    // The request buffer has to hold a browser's headers, which are far larger
    // than the request itself: a Chrome POST carries User-Agent, Accept,
    // Accept-Language, Accept-Encoding, Origin, Referer and Content-Type before
    // a single byte of form arrives, and that is comfortably over a kilobyte.
    // Sizing this for the request rather than for the client is how a portal
    // ends up working from curl and not from a phone.
    static constexpr std::size_t requestSize = 2048;

    // The page with sixteen networks in it, plus the poll script. Measured at
    // ~2.2 KiB with one network and ~3.2 KiB with sixteen; the headroom is for
    // long SSIDs, which escape to up to six bytes per character.
    //
    // This is STACK, not .bss - every service in main() is a local - so it is
    // charged against MIN_STACK_SIZE rather than against the buffer footprint
    // the boot log prints. See docs/WifiPortal.md.
    static constexpr std::size_t bodySize = 6144;

    // An SSID is 32 bytes and a WPA2 passphrase is 63; the buffers the decoded
    // form fields land in are sized from the protocol, not from the encoding.
    static constexpr std::size_t maxSsid = 32;
    static constexpr std::size_t maxPass = 64;

    // How long the answer gets to reach the wire before the link it travelled
    // over is taken away.
    static constexpr auto applyDelay = std::chrono::milliseconds{300};

    // `service`, not `bulk`: it answers one small request at a time and
    // never streams, so it has no business reserving arena blocks a transfer
    // could be using. Declared HERE, checked at construction - the call site
    // chooses the class, this is what catches the two drifting apart.
    static constexpr auto portClass = Kvasir::Net::PortClass::service;

    WifiPortal(Port                      port,
               Eth&                      eth,
               std::chrono::milliseconds idle = std::chrono::seconds{10})
      : port_{port}
      , eth_{eth}
      , idle_{idle} {
        Kvasir::Net::checkPortClass(port_, portClass, "portal");
    }

    // Tick, not now: see Tick.hpp.
    template<typename TickT>
    void service(TickT const& tick) {
        auto const now = tick.now;
        // FIRST, and outside every early return below.
        //
        // A join waiting for its page to be sent becomes due precisely when
        // there is no longer a connection - the reply has gone and the socket
        // has been released. Putting this after the `if(!conn_) return` that
        // follows means it is reachable only while a request is in flight, so
        // it never runs at all: the page answers "connecting to X" and the
        // radio quietly stays where it was. That is what happened, and the log
        // said "will join X once this page has been sent" and then nothing.
        if(pending_ != Pending::none && applyAt_ && now >= *applyAt_) { applyPending(); }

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

    // `portal` on the admin port. The scan table is what a device test needs to
    // see, and needing a browser to see it would mean it never got asserted on.
    template<typename Writer>
    bool command(Kvasir::Net::CommandLine const& cmd,
                 Writer&                         out) {
        if(!cmd.is("portal")) { return false; }

        if(cmd.word(1) == "scan") {
            auto const started = eth_.startScan();
            out.putLine(started ? std::string_view{"scan started"}
                                : Eth::describe(started.error()));
            // Every reply carries the sentinel, including this one-liner: the
            // reader on the far end blocks until it arrives, so a branch that
            // forgets it does not produce a short reply, it produces a hang
            // that looks like a dead device.
            return true;
        }

        out.putMetric("", "port", port_.number());
        out.putMetric("", "scanning", eth_.scanning() ? 1 : 0);
        auto const found = eth_.scanResults();
        out.putMetric("", "networks", static_cast<std::uint32_t>(found.size()));
        out.putMetric("", "heard", eth_.scanHeard());
        out.putMetric("", "hidden", eth_.scanHidden());
        out.putMetric("", "generation", eth_.scanGeneration());
        for(auto const& network : found) {
            // `<index> <rssi> <channel> <security> <ssid>`, with the SSID last
            // because it is the only field that can contain a space.
            out.put("net ");
            out.putInt(network.rssi);
            out.put(" ");
            out.putUint(network.channel);
            out.put(" ");
            out.put(Kvasir::CYW43::describe(network.security));
            out.put(" ");
            out.putLine(network.name());
        }
        return true;
    }

    static constexpr std::string_view usage() { return "portal [scan]"; }

private:
    using Body = Kvasir::Net::TextWriter<bodySize, 64>;
    using Head = Kvasir::Net::TextWriter<256>;

    void begin(time_point now) {
        deadline_ = now + idle_;
        clear();
    }

    void clear() {
        head_.clear();
        body_.clear();
        sent_     = 0;
        used_     = 0;
        answered_ = false;
    }

    [[nodiscard]] std::size_t total() const { return head_.size() + body_.size(); }

    // Head then body, as one stream. Two writers rather than one because the
    // header has to carry a Content-Length that is not known until the body is
    // finished - and a close-delimited response, while legal, makes the
    // status poll below depend on the connection dying to know it is done.
    void drain() {
        auto const head = head_.view();
        if(sent_ < head.size()) {
            auto const remaining = head.substr(sent_);
            sent_ += conn_.send(remaining);
            if(sent_ < head.size()) { return; }
        }
        auto const body = body_.view();
        auto const at   = sent_ - head.size();
        if(at < body.size()) {
            auto const remaining = body.substr(at);
            sent_ += conn_.send(remaining);
        }
        // Closed only once every byte has reached the send queue.
        if(sent_ >= total()) { release(); }
    }

    void collect(time_point now) {
        auto const room = std::span{request_}.subspan(used_);
        if(!room.empty()) { used_ += conn_.receive(std::as_writable_bytes(room)).size(); }

        std::string_view const pending{request_.data(), used_};
        auto const             end = Kvasir::Net::http::headersEnd(pending);
        if(!end) {
            // A client that fills the buffer without ever finishing its headers
            // gets an answer rather than the idle deadline: sitting silent for
            // ten seconds is indistinguishable from a broken device.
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

        // A body has to be complete before it can be decoded. Waiting for it is
        // the only reason this returns without answering once the headers are
        // in.
        auto const        declared = Kvasir::Net::http::contentLength(pending.substr(0, *end));
        std::size_t const have     = used_ - *end;
        if(declared) {
            if(*declared > request_.size() - *end) {
                respondStatus(now, "413 Content Too Large");
                return;
            }
            if(have < *declared) { return; }
        }
        std::string_view const body = pending.substr(*end, declared.value_or(0));

        route(now, line->method, Kvasir::Net::http::pathOf(line->target), body);
    }

    void route(time_point       now,
               std::string_view method,
               std::string_view path,
               std::string_view body) {
        bool const get  = method == "GET";
        bool const post = method == "POST";

        if(get && path == "/") { return respondPage(now); }
        if(get && path == "/status") { return respondStatusReport(now); }
        if(post && path == "/scan") { return handleScan(now); }
        if(post && path == "/mode") { return handleMode(now, body); }
        if(post && path == "/connect") { return handleConnect(now, body); }
        if(post) { return respondStatus(now, "405 Method Not Allowed"); }
        if(!get) { return respondStatus(now, "501 Not Implemented"); }

        // Every other GET is redirected to the page, and that single rule is
        // the whole captive-portal integration: Android asks for
        // /generate_204, Apple for /hotspot-detect.html, Windows for
        // /ncsi.txt, and each vendor adds more. Enumerating them is a list that
        // is always one release out of date; answering "the page is over here"
        // to anything we do not serve is not.
        redirect(now);
    }

    // ---- responses ---------------------------------------------------------

    // Header lines end in CRLF, not LF. Most clients tolerate a bare LF and
    // curl will not even mention it, which is exactly why getting it wrong here
    // survives every test done by hand and then fails against something
    // stricter.
    static constexpr std::string_view crlf{"\r\n"};

    void putHeader(std::string_view name,
                   std::string_view value) {
        head_.put(name);
        head_.put(": ");
        head_.put(value);
        head_.put(crlf);
    }

    void finish(time_point       now,
                std::string_view status,
                std::string_view contentType,
                std::string_view extraHeader = {}) {
        head_.clear();
        head_.put("HTTP/1.1 ");
        head_.put(status);
        head_.put(crlf);
        if(!contentType.empty()) { putHeader("Content-Type", contentType); }
        head_.put(extraHeader);
        head_.put("Content-Length: ");
        head_.putUint(static_cast<std::uint32_t>(body_.size()));
        head_.put(crlf);
        // One request per connection. Keep-alive would mean tracking where one
        // request ends and the next begins in the same buffer, for a page that
        // is fetched once.
        putHeader("Connection", "close");
        // Nothing here is worth a second look, and a cached provisioning page
        // showing a stale network list is actively misleading.
        putHeader("Cache-Control", "no-store");
        head_.put(crlf);

        answered_ = true;
        sent_     = 0;
        // The reply must reach the wire before anything that takes the network
        // away underneath it, so the deadline covers the drain rather than
        // ending at the moment of answering.
        deadline_ = now + idle_;
    }

    void respondStatus(time_point       now,
                       std::string_view status) {
        body_.clear();
        body_.putLine(status);
        finish(now, status, "text/plain");
    }

    void redirect(time_point now) {
        body_.clear();
        head_.clear();
        // Absolute, not "/": the probe URL belongs to somebody else's host, so
        // a relative redirect would send the phone back to gstatic.com.
        Head location{};
        location.put("Location: http://");
        putOurAddress(location);
        location.put("/");
        location.put(crlf);
        finish(now, "302 Found", {}, location.view());
    }

    void respondStatusReport(time_point now) {
        body_.clear();
        // The same `<name> <value>` shape the admin port uses, so the poll
        // script and a test script can read the same bytes.
        body_.put("role ");
        body_.putLine(eth_.mode() == Eth::Mode::accessPoint ? std::string_view{"ap"}
                                                            : std::string_view{"sta"});
        body_.put("state ");
        body_.putLine(describeStatus(eth_.status()));
        body_.put("ssid ");
        body_.putLine(eth_.network());
        body_.put("ip ");
        putOurAddress(body_);
        body_.putLine("");
        body_.put("error ");
        body_.putLine(describeJoinError(eth_.lastJoinError()));
        body_.putMetric("", "scanning", eth_.scanning() ? 1 : 0);
        body_.putMetric("", "networks", static_cast<std::uint32_t>(eth_.scanResults().size()));
        // The two counts that make "1 network" believable. Without them a
        // correct scan of air that holds one named network on three channels
        // is indistinguishable from a broken one.
        body_.putMetric("", "heard", eth_.scanHeard());
        body_.putMetric("", "hidden", eth_.scanHidden());
        body_.putMetric("", "scanned_once", eth_.scannedOnce() ? 1 : 0);
        // The page compares this against the value baked into it when it was
        // rendered. See the script in respond_page.
        body_.putMetric("", "generation", eth_.scanGeneration());
        // The STATION network, whichever role is running - what the mode button
        // offers to go back to. `ssid` above is the current role's, which in
        // access-point mode is the access point's own name.
        body_.put("home ");
        body_.putLine(staSsid());
        // The access point's own identity, readable from station mode. A test
        // that wants to make the device an access point and then join it should
        // ask the device what it will call itself rather than keep its own copy
        // of main.cpp's kApConfig - a copy is a thing that drifts, and the
        // symptom of drift here is "the AP never appeared", which reads as a
        // radio fault.
        body_.put("ap_ssid ");
        body_.putLine(apSsid());
        body_.put("ap_ip ");
        putApAddress(body_);
        body_.putLine("");
        finish(now, "200 OK", "text/plain");
    }

    void handleScan(time_point now) {
        auto const started = eth_.startScan();
        if(!started) { UC_LOG_D("portal: scan refused - {}", Eth::describe(started.error())); }
        // Back to the page either way, with 303 so a reload does not re-post.
        // The page shows whether a scan is running, which is a better answer
        // than an error page for "you pressed rescan twice".
        body_.clear();
        head_.clear();
        finish(now, "303 See Other", {}, "Location: /\r\n");
    }

    void handleConnect(time_point       now,
                       std::string_view body) {
        namespace H = Kvasir::Net::http;

        std::array<char, maxSsid> ssidBuffer{};
        std::array<char, maxSsid> otherBuffer{};
        std::array<char, maxPass> passBuffer{};
        auto const                picked = H::formField(body, "ssid", ssidBuffer);
        auto const                typed  = H::formField(body, "other", otherBuffer);
        auto const                pass   = H::formField(body, "pass", passBuffer);

        // A typed name wins over the list, and is the ONLY way to reach an
        // access point that suppresses its SSID - which a scan can count but
        // never name. The list's last entry selects an empty value precisely so
        // that choosing it falls through to here.
        auto const ssid = (typed && !typed.value.empty()) ? typed : picked;
        if(typed.status == H::Field::Status::tooLong || typed.status == H::Field::Status::badEscape)
        {
            return respondFieldError(now, Which::ssid, typed.status);
        }
        if(!ssid || ssid.value.empty()) {
            return respondFieldError(now, Which::ssid, H::Field::Status::absent);
        }
        // An absent passphrase is an open network; a malformed or over-long one
        // is not the same thing and must not silently become one.
        if(!pass && pass.status != H::Field::Status::absent) {
            return respondFieldError(now, Which::passphrase, pass.status);
        }

        // Validate NOW, act LATER. The join is not started here.
        //
        // The driver leaves a network only a moment after it was asked to (its
        // leaveDelay), for a change of role as for another network. That moment
        // begins with the call, and this page is still to be built and sent: the
        // portal counts its own (applyDelay) from the end of the page instead.
        //
        // So the credentials are copied, the reply is written, and the join
        // happens once those bytes have gone. `check_credentials` has already
        // run inside a trial connect below, so a bad passphrase is still
        // reported on THIS page rather than swallowed by the deferral.
        if(auto const bad = Kvasir::CYW43::checkCredentials(ssid.value, pass.value, false)) {
            return respondMessage(now, "400 Bad Request", Kvasir::CYW43::describe(*bad));
        }
        pendingSsidLen_ = static_cast<std::uint8_t>(ssid.value.size());
        std::copy_n(ssid.value.begin(), pendingSsidLen_, pendingSsid_.begin());
        pendingPassLen_ = static_cast<std::uint8_t>(pass.value.size());
        std::copy_n(pass.value.begin(), pendingPassLen_, pendingPass_.begin());
        pending_ = Pending::join;

        // The passphrase is NOT logged, here or anywhere else.
        UC_LOG_D("portal: will join \"{}\" once this page has been sent", ssid.value);

        body_.clear();
        body_.put("<!doctype html><meta charset=utf-8><title>connecting</title>");
        body_.put("<p>Connecting to <b>");
        Kvasir::Net::http::putEscaped(body_, ssid.value);
        body_.put(
          "</b>.</p><p>This access point is about to go away. If the board joins, it "
          "will be on that network; if it does not, it comes back here after about "
          "half a minute.</p>");
        finish(now, "200 OK", "text/html; charset=utf-8");
    }

    // The change, once the page that announced it has left.
    void applyPending() {
        auto const what = pending_;
        pending_        = Pending::none;
        applyAt_.reset();

        if(what == Pending::accessPoint) {
            auto const started = eth_.startAp();
            UC_LOG_C("portal: switching to access point{}",
                     started ? std::string_view{} : std::string_view{" - refused"});
            if(!started) { UC_LOG_C("portal: {}", Eth::describe(started.error())); }
            return;
        }
        if(what == Pending::station) {
            auto const back = eth_.connect();
            UC_LOG_C("portal: rejoining \"{}\"", eth_.network());
            if(!back) { UC_LOG_C("portal: {}", Eth::describe(back.error())); }
            return;
        }

        std::string_view const ssid{pendingSsid_.data(), pendingSsidLen_};
        auto const             joining = eth_.connect({
          .ssid       = ssid,
          .passphrase = std::string_view{pendingPass_.data(), pendingPassLen_}
        });
        if(joining) {
            UC_LOG_C("portal: joining \"{}\"", ssid);
        } else {
            UC_LOG_C("portal: could not join \"{}\" - {}", ssid, Eth::describe(joining.error()));
        }
        // Not kept a moment longer than it takes to use.
        pendingPass_.fill('\0');
        pendingPassLen_ = 0;
    }

    // `POST /mode` with `to=ap` or `to=sta`.
    //
    // The access point is what makes this page testable from a phone: there is
    // no other way to reach a device that is not on a network you are already
    // on. It is also the one control here that can leave you with nothing, so
    // two things guard it - the button always offers the way BACK, and
    // ProvisionFallback returns the radio to station mode by itself if the
    // access point never comes up.
    void handleMode(time_point       now,
                    std::string_view body) {
        namespace H = Kvasir::Net::http;
        std::array<char, 8> buffer{};
        auto const          to = H::formField(body, "to", buffer);
        if(!to) { return respondMessage(now, "400 Bad Request", "No mode was given."); }

        if(to.value == "ap") {
            if constexpr(!Eth::apRole) {
                return respondMessage(now,
                                      "400 Bad Request",
                                      "This firmware has no access-point role.");
            } else {
                pending_ = Pending::accessPoint;
                body_.clear();
                body_.put(
                  "<!doctype html><meta charset=utf-8><title>access point</title>"
                  "<p>Starting the access point. Join <b>");
                Kvasir::Net::http::putEscaped(body_, apSsid());
                body_.put(
                  "</b> from your phone and this page should open by itself; if it "
                  "does not, browse to <b>");
                putApAddress(body_);
                body_.put(
                  "</b>.</p><p>If it never comes up, the board returns to its network "
                  "on its own after about twenty seconds.</p>");
                finish(now, "200 OK", "text/html; charset=utf-8");
                return;
            }
        }
        if(to.value == "sta") {
            if constexpr(!Eth::stationRole) {
                return respondMessage(now, "400 Bad Request", "This firmware has no station role.");
            } else {
                pending_ = Pending::station;
                body_.clear();
                body_.put(
                  "<!doctype html><meta charset=utf-8><title>station</title>"
                  "<p>Rejoining <b>");
                Kvasir::Net::http::putEscaped(body_, staSsid());
                body_.put("</b>. This access point is about to go away.</p>");
                finish(now, "200 OK", "text/html; charset=utf-8");
                return;
            }
        }
        respondMessage(now, "400 Bad Request", "Unknown mode.");
    }

    void respondMessage(time_point       now,
                        std::string_view status,
                        std::string_view message) {
        body_.clear();
        body_.put("<!doctype html><meta charset=utf-8><title>error</title><p>");
        Kvasir::Net::http::putEscaped(body_, message);
        body_.put("</p><p><a href=\"/\">Back</a></p>");
        finish(now, status, "text/html; charset=utf-8");
    }

    // ---- the page ----------------------------------------------------------

    void respondPage(time_point now) {
        // Arriving at the page IS asking to see what is in range, so the first
        // visit of a boot starts a sweep by itself. Showing an empty table and
        // waiting to be told to scan makes a working device look broken, which
        // is the failure this whole page exists to avoid.
        if(!eth_.scannedOnce() && !eth_.scanning()) { (void)eth_.startScan(); }

        body_.clear();
        body_.put(
          "<!doctype html><meta charset=utf-8>"
          "<meta name=viewport content=\"width=device-width,initial-scale=1\">"
          "<title>WiFi setup</title>"
          "<style>body{font:16px system-ui,sans-serif;margin:2rem auto;max-width:26rem;"
          "padding:0 1rem}select,input,button{font:inherit;width:100%;padding:.5rem;"
          "margin:.25rem 0 1rem;box-sizing:border-box}"
          "#s{padding:.5rem;border-radius:.3rem;background:#eee;font-size:.9rem}"
          "#h{color:#666;font-size:.8rem;margin:.25rem 0 1rem}"
          "button[disabled]{opacity:.5}</style><h1>WiFi setup</h1>"
          "<div id=s>&hellip;</div><div id=h></div>");

        auto const found = eth_.scanResults();

        body_.put(
          "<form method=post action=\"/connect\"><label>Network"
          "<select name=ssid id=n>");
        for(auto const& network : found) {
            body_.put("<option value=\"");
            // The SSID reaches the document twice - once inside an attribute
            // and once as text - and both are 32 bytes chosen by whoever put
            // that access point there.
            Kvasir::Net::http::putEscaped(body_, network.name());
            body_.put("\">");
            Kvasir::Net::http::putEscaped(body_, network.name());
            body_.put(" (");
            body_.putInt(network.rssi);
            body_.put(" dBm, ch");
            body_.putUint(network.channel);
            if(network.security != Kvasir::CYW43::Security::open) { body_.put(", secured"); }
            body_.put(")</option>");
        }
        // Typing a name is the only way to join an access point that suppresses
        // its own - and on the bench this was written on, most of them do.
        body_.put(
          "<option value=\"\">(type a name below)</option></select></label>"
          "<label>Or a network not listed"
          "<input name=other autocomplete=off placeholder=\"hidden network name\">"
          "</label>"
          "<label>Passphrase<input type=password name=pass autocomplete=off "
          "placeholder=\"leave empty for an open network\"></label>"
          "<button type=submit>Connect</button></form>"
          "<form method=post action=\"/scan\">"
          "<button type=submit id=b>Scan again</button></form>");

        // The mode button, and the way back from it.
        //
        // This is how the page gets tested from a phone at all: a phone cannot
        // reach a device that is not on a network the phone is already on, so
        // the board has to become the network. The label is rendered for the
        // role the device is in NOW and corrected by the poll if that changes,
        // and the reverse direction is always the offer - a control that can
        // only be pressed one way is how you end up with no way back.
        if constexpr(Eth::apRole && Eth::stationRole) {
            bool const serving = eth_.mode() == Eth::Mode::accessPoint;
            body_.put("<form method=post action=\"/mode\"><input type=hidden name=to value=");
            body_.put(serving ? "sta" : "ap");
            body_.put("><button type=submit id=m>");
            if(serving) {
                body_.put("Rejoin ");
                Kvasir::Net::http::putEscaped(body_, staSsid());
            } else {
                body_.put("Become an access point (");
                Kvasir::Net::http::putEscaped(body_, apSsid());
                body_.put(")");
            }
            body_.put("</button></form>");
        }

        // The state is driven ENTIRELY by the poll, never by what was true when
        // this page was rendered.
        //
        // That distinction is the bug this replaced. Pressing Scan posts, gets a
        // 303, and the browser re-fetches this page WHILE the sweep is running -
        // so the button rendered "Scanning..." and then never changed again,
        // because nothing re-renders a static page. It looked like a scan that
        // never finished. Now the render is just a starting point: `scanning`
        // drives the button, and the 1 -> 0 edge reloads the list.
        body_.put("<script>const g0=");
        body_.putUint(eth_.scanGeneration());
        body_.put(
          ";async function t(){let v={};try{"
          "const r=await fetch('/status',{cache:'no-store'});"
          "(await r.text()).split('\\n').forEach(l=>{const i=l.indexOf(' ');"
          "if(i>0)v[l.slice(0,i)]=l.slice(i+1)});"
          "}catch(e){document.getElementById('s').textContent='offline';return}"
          "const sc=v.scanning=='1',b=document.getElementById('b');"
          "b.disabled=sc;b.textContent=sc?'Scanning\\u2026':'Scan again';"
          "document.getElementById('s').textContent=sc"
          "?'Scanning\\u2026 '+v.networks+' so far':"
          "v.state+(v.ssid?' \\u2013 '+v.ssid:'')+"
          "(v.ip&&v.ip!='0.0.0.0'?' @ '+v.ip:'')+"
          "(v.error&&v.error!='none'?' ('+v.error+')':'');"
          // The counts, so "1 network" is legible as an answer rather
          // than as a failure. 2.4 GHz only is worth saying out loud:
          // the chip cannot see 5 GHz at all, and a laptop standing
          // next to it will list networks this never can.
          "const m=document.getElementById('m');"
          "if(m&&v.role){const ap=v.role=='ap';"
          "m.parentElement.querySelector('[name=to]').value=ap?'sta':'ap';"
          "m.textContent=ap?('Rejoin '+(v.home||'a network')):"
          "'Become an access point'}"
          "document.getElementById('h').textContent=v.scanned_once=='1'?"
          "v.networks+' network(s) from '+v.heard+' access points heard, '"
          "+v.hidden+' unnamed. 2.4 GHz only.':'';"
          // What makes the list refresh itself, and why it is a
          // COMPARISON rather than an edge.
          //
          // Watching `scanning` for a 1 -> 0 transition is the obvious
          // version and it is broken: a sweep takes about a second and
          // this polls every 1.5, so the poll routinely never sees
          // `scanning` true at all. The transition is missed, no reload
          // happens, and the page then shows a live count of three
          // networks above a dropdown listing one - which is precisely
          // how this was reported. The generation number is a value,
          // not an event, so no amount of bad luck with the two clocks
          // can lose it.
          // ...but never while somebody is filling the form in. A
          // reload is a re-render, and a re-render throws away a
          // half-typed passphrase and a chosen network. This bit me
          // driving the page by hand: a sweep finished between choosing
          // the network and typing the key, and the selection silently
          // reverted. If anything has been entered, the list waits -
          // pressing Connect matters more than showing one more
          // network, and Scan again is right there when it does not.
          "if(v.generation!==undefined&&+v.generation!==g0){"
          "const p=document.querySelector('[name=pass]').value,"
          "o=document.querySelector('[name=other]').value,"
          "n=document.getElementById('n');"
          "if(!p&&!o&&n.selectedIndex===0){location.reload();return}"
          "document.getElementById('s').textContent="
          "'New scan results \\u2013 press Scan again to show them.'}"
          "}t();setInterval(t,1500);</script>");

        if(body_.truncated()) {
            // The reserve exists for exactly this: the page can lose its tail
            // and must not lose the fact that it did.
            body_.putTrailer("<p><b>page truncated</b></p>");
        }
        finish(now, "200 OK", "text/html; charset=utf-8");
    }

    // ---- small helpers -----------------------------------------------------

    // What the access point calls itself, and where it will answer. Taken from
    // the driver's stored configuration rather than from a constant here, so
    // the page cannot tell you to join an SSID the radio does not serve.
    [[nodiscard]] std::string_view staSsid() const {
        if constexpr(Eth::stationRole) {
            return eth_.staNetwork();
        } else {
            return {};
        }
    }

    [[nodiscard]] std::string_view apSsid() const {
        if constexpr(Eth::apRole) {
            return eth_.apNetwork();
        } else {
            return {};
        }
    }

    template<typename Sink>
    void putApAddress(Sink& sink) {
        if constexpr(Eth::apRole) {
            // Bound to a local: the address is returned by value, and taking a
            // span of a temporary's member is a dangling read.
            auto const address = eth_.apAddress();
            sink.putOctetsDec(std::as_bytes(std::span{address.octets}), '.');
        }
    }

    // The address this device is answering on. Used both for the status line
    // and for the captive-portal redirect, so the two cannot disagree.
    template<typename Sink>
    void putOurAddress(Sink& sink) {
        sink.putOctetsDec(std::as_bytes(std::span{eth_.host.ip.octets}), '.');
    }

    static constexpr std::string_view describeStatus(typename Eth::Status status) {
        using S = typename Eth::Status;
        switch(status) {
        case S::off:         return "off";
        case S::starting:    return "starting";
        case S::loading:     return "loading";
        case S::configuring: return "configuring";
        case S::idle:        return "idle";
        case S::joining:     return "joining";
        case S::connected:   return "connected";
        case S::serving:     return "serving";
        }
        return "?";
    }

    static constexpr std::string_view describeJoinError(typename Eth::JoinError error) {
        using J = typename Eth::JoinError;
        switch(error) {
        case J::none:    return "none";
        case J::fail:    return "failed: a wrong passphrase, or a poor link";
        case J::nonet:   return "network not found";
        case J::badauth: return "wrong passphrase";
        }
        return "?";
    }

    // A person reading this has one thing they can act on, so say which field
    // and what is wrong with it. "Could not read the form" is what this used to
    // be worth saying and it told nobody anything.
    enum class Which : std::uint8_t { ssid, passphrase };

    void respondFieldError(time_point                       now,
                           Which                            which,
                           Kvasir::Net::http::Field::Status status) {
        using S                  = Kvasir::Net::http::Field::Status;
        bool const       pass    = which == Which::passphrase;
        std::string_view message = "the form could not be decoded";
        if(status == S::absent) {
            message = pass ? "No passphrase was sent." : "No network was chosen.";
        } else if(status == S::tooLong) {
            message = pass ? "That passphrase is longer than this device can store."
                           : "That network name is longer than this device can store.";
        }
        respondMessage(now, "400 Bad Request", message);
    }

    void release() {
        if(conn_ && !conn_.closed()) { conn_.close(); }
        conn_ = Stream{};
        clear();
        // The reply is in the send queue and the connection is closing. Give
        // the wire a moment to actually carry it before the network goes away
        // underneath it - the same order of delay, and the same reason, as the
        // driver's leaveDelay.
        if(pending_ != Pending::none && !applyAt_) { applyAt_ = Clock::now() + applyDelay; }
    }

    Port                          port_;
    Eth&                          eth_;
    std::chrono::milliseconds     idle_;
    Stream                        conn_{};
    Head                          head_{};
    Body                          body_{};
    std::size_t                   sent_{0};
    bool                          answered_{false};
    std::array<char, requestSize> request_{};
    std::size_t                   used_{0};
    time_point                    deadline_{};
    // What is waiting for its own reply to be sent. Every one of these takes
    // away the link the request arrived over, so none of them may happen inline.
    enum class Pending : std::uint8_t { none, join, accessPoint, station };

    Pending                   pending_{Pending::none};
    std::array<char, maxSsid> pendingSsid_{};
    std::array<char, maxPass> pendingPass_{};
    std::uint8_t              pendingSsidLen_{0};
    std::uint8_t              pendingPassLen_{0};
    std::optional<time_point> applyAt_{};
};

template<typename Port,
         typename Eth>
WifiPortal(Port,
           Eth&) -> WifiPortal<Port,
                               Eth>;

template<typename Port,
         typename Eth>
WifiPortal(Port,
           Eth&,
           std::chrono::milliseconds) -> WifiPortal<Port,
                                                    Eth>;
