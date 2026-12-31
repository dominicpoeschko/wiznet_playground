#pragma once
// When the network we were told to join is not there, become a network.
//
// This is what makes the provisioning portal reachable in the one situation it
// exists for. Without it the portal is only usable from a network the board has
// already joined - so a board carried somewhere new sits joining nothing, with
// the page that could fix that served on an address nobody can reach.
//
// POLICY, NOT MECHANISM, and deliberately here rather than in the driver - the
// same split ApServices.hpp makes and for the same reason. The driver knows how
// to start an access point; whether a station that has not joined in half a
// minute SHOULD is an application's decision, and a sensor in a cupboard that
// retries for a week is as reasonable an answer as this one.
//
// It does NOT simply switch one way, and the reason is a board that had to be
// recovered over SWD to learn it. The first version fell back to the access
// point and never left, on the grounds that somebody was now looking at the
// portal and typing. That is true only if the access point actually comes up.
// When it does not - and on this bench it did not - the board sits in a restart
// loop with no station link, no access point and no way back: a trapdoor with
// the network on the far side of it. So a fallback that does not produce a
// working access point within ApGrace is undone, and after MaxApAttempts the
// device stays a station, because a station that keeps retrying will recover by
// itself when its network returns and a dead access point never will.
//
// And it does NOT fall back from a network the station has been on since it
// booted (dominic, 2026-11-27: "Stay a station once joined"). That network
// exists and its passphrase was right; when it is gone it is gone for a while -
// a router that reboots, an access point without power - and it comes back. An
// access point raised then, and left standing, takes the board off its network
// for good: twice on the bench a lost link ended there, and the board served
// its portal to nobody until something reset it. So such a station keeps
// trying, for as long as it takes. The access point is for a station that has
// NOT joined the network it is asked to join since boot: carried somewhere
// new, given a wrong passphrase, or sent by the portal to a network that is
// not there. "The network it is asked to join" is a name and a passphrase: one
// given anew for the network in use (`wifi sta`, `mode sta`, the portal) has
// joined nothing yet, and mistyped it brings the access point too. A passphrase
// changed at the router is the case this gives up: the board retries until it
// is power-cycled, and then it has never joined.
//
// The time a station has to join is time its radio looked for the network. A
// radio that says nothing any more looks for none: the driver restarts it
// within seconds (Cyw43Raw::watchChip), and the time counts from there. Before,
// a chip that had died at its first join used the thirty seconds up, and the
// board sat on its access point for apUnused beside a network that was there
// all along. A radio that falls silent again and again gets silentLimit in all:
// what stops it as a station may not stop it as an access point, and a board
// that can be reached that way is worth the try.
//
// Nor does an access point it raised itself stand for ever: the network may
// only have been late. After a power cut the board is up in seconds and the
// router in minutes, and the board sat on its access point until somebody came.
// So once nobody has been heard on it for apUnused, the station looks for its
// network again, for one grace, and the access point is back if it is not
// there. Somebody who is on it is heard (the page asks every 1.5 s), and it
// stays. The same when the access point fails: after maxApAttempts it is tried
// once per apRetry, not never again. An access point that was ASKED for
// (`mode ap`, the portal's button) and came up is left to whoever asked.

#include <chrono>
#include <cstdint>
#include <kvasir/Net/LineCommandServer.hpp>
#include <optional>
#include <string_view>
#include <uc_log/uc_log.hpp>

template<typename Eth>
class ProvisionFallback {
public:
    using Clock      = typename Eth::Clock;
    using time_point = typename Clock::time_point;

    // Long enough to cover a normal join and its retries - a first join on this
    // board routinely fails its key exchange and succeeds on the second attempt,
    // which costs about six seconds - and short enough that somebody holding the
    // board does not conclude it is dead.
    static constexpr auto defaultGrace = std::chrono::seconds{30};

    // The most a radio that keeps falling silent may put that off.
    static constexpr auto silentLimit = std::chrono::minutes{3};

    // How long the access point gets to come up before the fallback is judged a
    // failure and undone. A working AP reaches ready() in a couple of seconds;
    // a failing one restarts the chip about every 1.8 s and never will.
    static constexpr auto apGrace = std::chrono::seconds{20};

    // How many times in a row to try becoming an access point that does not come
    // up before staying a station ...
    static constexpr int maxApAttempts = 2;
    // ... and how long until it is tried once more.
    static constexpr auto apRetry = std::chrono::minutes{10};

    // How long an access point this object raised may hear nobody before the
    // station looks for its network again.
    static constexpr auto apUnused = std::chrono::minutes{5};

    explicit ProvisionFallback(Eth&                      eth,
                               std::chrono::milliseconds grace = defaultGrace)
      : eth_{eth}
      , grace_{grace} {}

    // Pumped from the main loop UNCONDITIONALLY, not from inside the
    // `eth.ready()` branch: a station that never joins is never ready, and that
    // is precisely the case this exists to handle.
    // Runs even while the link is down (Pump::always) - a station that never
    // joins is never ready, and this exists precisely for that state.
    static constexpr auto pump = Kvasir::Net::Pump::always;

    // Tick, not now: see Tick.hpp.
    template<typename TickT>
    void service(TickT const& tick) {
        // maybe_unused: the single-role instantiation discards the branch
        // that reads it.
        [[maybe_unused]] auto const now = tick.now;
        if constexpr(!Eth::apRole || !Eth::stationRole) {
            return;   // nothing to fall back from, or nothing to fall back to
        } else {
            if(eth_.mode() == Eth::Mode::accessPoint) {
                superviseAp(now);
                return;
            }
            superviseStation(now);
        }
    }

private:
    void superviseStation(time_point now) {
        apSince_.reset();
        heardAt_.reset();
        if(onAp_) {
            // Back from an access point: a grace of its own, and the fallback
            // may fire again - the portal may have sent the station to a
            // network that is not there.
            onAp_   = false;
            fallen_ = false;
            since_.reset();
        }
        // Already asked for the access point? Then stop deciding.
        //
        // start_ap() does not switch on the spot - the driver defers the role
        // change by RoleSwitchDelay so replies get out - so for ~300 ms
        // afterwards the mode is still `station`, still not ready, and the
        // grace timer is still expired. Without this guard every poll pass in
        // that window calls fall_back() again: the log showed the same
        // "no network joined - starting the access point" line five times at
        // one timestamp, and each one spent an attempt, so the two-attempt
        // budget was gone before the access point had been tried once.
        if(fallen_) { return; }

        if(eth_.ready()) {
            // Joined. The clock only means anything while unjoined, so a link
            // that drops later gets the full grace again rather than an
            // already-expired timer.
            since_.reset();
            everJoined_ = true;
            keeping_    = false;
            return;
        }

        // A wrong passphrase does not get better by being waited out - but ONLY
        // if it was ever plausible that the passphrase is wrong.
        //
        // This is the second half of the recovery above. `join_error()` reports
        // badauth for a rejected authentication, and an authentication is also
        // rejected in the ordinary course of being deauthenticated and
        // re-associating - which is what a link drop looks like. The board had
        // been happily joined for two and a half minutes when this fired,
        // logged "the passphrase was refused", and took the trapdoor. A
        // passphrase that worked a moment ago has not become wrong, so once a
        // join has succeeded this boot the fast path is off and the timer
        // decides.
        // (Not without an access point to fall back to: then the timer asks.)
        if(!everJoined_ && !refused_ && eth_.lastJoinError() == Eth::JoinError::badauth) {
            fallBack(now, "the passphrase was refused");
            return;
        }

        if(!since_) {
            lookFrom(now);
            return;
        }
        if(auto const silent = eth_.silentRestarts(); silent != silentRestarts_) {
            silentRestarts_ = silent;
            lookingSince_   = now;
        }
        if(now - lookingSince_ < grace_ && now - *since_ < silentLimit) { return; }
        if(eth_.joinedAsGiven()) {
            // The network this station has been on: it keeps looking for it.
            if(!keeping_) {
                keeping_ = true;
                ++keptStation_;
                UC_LOG_W(
                  "provision: the network this station was on is gone - it keeps trying, no access "
                  "point");
            }
            return;
        }
        fallBack(now, "no network joined");
    }

    // The access point is up, or it is not and something has to give.
    void superviseAp(time_point now) {
        since_.reset();
        onAp_ = true;
        if(eth_.ready()) {
            apSince_.reset();
            apAttempts_ = 0;
            gaveUpAt_.reset();
            if(fallen_) { leaveUnused(now); }
            return;
        }
        // No network to go back to: the driver goes on trying the access point.
        if(!eth_.hasStationConfig()) {
            apSince_.reset();
            return;
        }
        // Supervise EVERY access point that never comes up, not only the ones
        // this object asked for.
        //
        // The earlier version returned here unless it had started the AP
        // itself, reasoning that one asked for deliberately - `mode ap`, or the
        // portal's own button - belongs to whoever asked. That reasoning is
        // exactly backwards for an AP that never reaches ready(): it is serving
        // nobody, there is nobody to yank it away from, and leaving it running
        // strands the device with no station link and no portal. An AP that DID
        // come up is protected by the ready() check above and is never touched,
        // which is the case that reasoning was actually about.
        if(!apSince_) {
            apSince_ = now;
            return;
        }
        if(now - *apSince_ < apGrace) { return; }

        apSince_.reset();
        bool const wasAutomatic = fallen_;
        fallen_                 = false;
        // Only the AUTOMATIC fallback counts against the cap. A person pressing
        // the button gets to keep trying; the point of the cap is to stop this
        // object looping on its own.
        if(wasAutomatic && apAttempts_ >= maxApAttempts) {
            gaveUpAt_ = now;
            UC_LOG_C(
              "provision: the access point will not come up after {} attempts - "
              "staying a station, which at least keeps trying; the next one in {}",
              apAttempts_,
              apRetry);
        } else {
            UC_LOG_C("provision: the access point did not come up - back to station mode");
        }
        auto const back = eth_.connect();
        if(!back) {
            UC_LOG_C("provision: could not return to station mode - {}",
                     Eth::describe(back.error()));
        }
    }

    // An access point this object raised, and serving. Somebody on it is heard:
    // then nothing moves. With nobody there for apUnused, and a network to look
    // for, the station looks for it.
    void leaveUnused(time_point now) {
        auto const heard = eth_.host.stats.framesReceived;
        if(!heardAt_ || heard != heard_ || !eth_.hasStationConfig()) {
            heard_   = heard;
            heardAt_ = now;
            return;
        }
        if(now - *heardAt_ < apUnused) { return; }
        heardAt_.reset();
        UC_LOG_I("provision: nobody on the access point - looking for the network again");
        // Cannot be refused: there is a network, and the role is compiled in.
        (void)eth_.connect();
    }

public:
    // `provision` on the admin port.
    //
    // A service that answers a question implements command(), which is the
    // convention that keeps main.cpp a wiring diagram. What it answers here is
    // one a test cannot get any other way: seeing the board in AP mode does not
    // say whether it was ASKED to be one or fell back to it, and those are
    // different outcomes to assert on.
    template<typename Writer>
    bool command(Kvasir::Net::CommandLine const& cmd,
                 Writer&                         out) {
        if(!cmd.is("provision")) { return false; }
        out.putMetric("", "fallback_available", (Eth::apRole && Eth::stationRole) ? 1U : 0U);
        out.putMetric("", "fallback_triggered", fallen_ ? 1U : 0U);
        out.putMetric("", "grace_ms", static_cast<std::uint32_t>(grace_.count()));
        out.putMetric("", "waiting", since_.has_value() ? 1U : 0U);
        // The three that say whether the recovery path has been exercised, and
        // how it went. `ap_attempts` counts the automatic ones since an access
        // point last came up; above zero with `gave_up` set is the trapdoor
        // case, recovered (and tried again after apRetry).
        out.putMetric("", "ever_joined", everJoined_ ? 1U : 0U);
        // The station has been on the network it is asked to join, so it will not fall back from it; and how
        // often the grace ran out on such a network and it stayed a station.
        out.putMetric("", "joined_this_network", eth_.joinedAsGiven() ? 1U : 0U);
        out.putMetric("", "kept_station", keptStation_);
        out.putMetric("", "ap_attempts", static_cast<std::uint32_t>(apAttempts_));
        out.putMetric("", "gave_up", gaveUpAt_ ? 1U : 0U);
        return true;
    }

    static constexpr std::string_view usage() { return "provision"; }

    // Whether the access point asked for or running now is the fallback's.
    [[nodiscard]] bool triggered() const { return fallen_; }

private:
    void lookFrom(time_point now) {
        since_        = now;
        lookingSince_ = now;
    }

    void fallBack(time_point                        now,
                  [[maybe_unused]] std::string_view why) {
        // The access point has shown lately that it will not come up.
        if(gaveUpAt_ && now - *gaveUpAt_ < apRetry) { return; }
        auto const started = eth_.startAp();
        if(!started) {
            // Most likely no AP configuration was ever given. Say so once:
            // silently not falling back is the failure this whole file is
            // about, and it must not be reintroduced by the fallback itself.
            // Asked again after another grace: `wifi ap` may have given one.
            if(!refused_) {
                UC_LOG_C("provision: {} but the access point could not start - {}",
                         why,
                         Eth::describe(started.error()));
            }
            refused_ = true;
            lookFrom(now);
            return;
        }
        refused_ = false;
        fallen_  = true;
        ++apAttempts_;
        UC_LOG_C("provision: {} - starting the access point so the portal can be reached", why);
    }

    Eth&                      eth_;
    std::chrono::milliseconds grace_;
    std::optional<time_point> since_{};   // unjoined since
    time_point    lookingSince_{};   // ... with a radio that has not been restarted for its silence
    std::uint32_t silentRestarts_{0};
    std::optional<time_point> apSince_{};        // access point asked for, not up since
    std::optional<time_point> heardAt_{};        // somebody last heard on our access point
    std::optional<time_point> gaveUpAt_{};       // it did not come up, maxApAttempts times
    std::uint32_t             heard_{0};         // frames received by then
    bool                      fallen_{false};    // the access point is this object's doing
    bool                      onAp_{false};      // the driver has been in that role since
    bool                      refused_{false};   // there was no access point to start
    bool                      everJoined_{false};
    int                       apAttempts_{0};
    bool          keeping_{false};   // the grace ran out on its network: it stays a station
    std::uint32_t keptStation_{0};
};

template<typename Eth>
ProvisionFallback(Eth&) -> ProvisionFallback<Eth>;

template<typename Eth>
ProvisionFallback(Eth&,
                  std::chrono::milliseconds) -> ProvisionFallback<Eth>;
