#pragma once
// Network status on the one LED the board has.
//
// Each pattern is one bit per 100 ms slot, MSB first over a 1.6 s cycle, so
// the states are told apart by counting blinks rather than by brightness or
// rate alone - which is the only thing that works across a room.

#include <array>
#include <chrono>
#include <cstdint>
#include <uc_log/uc_log.hpp>

template<typename Eth, typename Clock>
class StatusLed {
public:
    enum class State : std::uint8_t { noLink = 0, link, ipv4, ipv6, both };

    explicit StatusLed(Eth& eth) : eth_{eth} {}

    // The LED reports link state, so it must run while the link is down.
    static constexpr auto pump = Kvasir::Net::Pump::always;

    // Tick, not now: see Tick.hpp.
    template<typename TickT>
    void service(TickT const& tick) {
        auto const now = tick.now;
        if(now < next_) { return; }
        next_ = now + std::chrono::milliseconds{100};

        State const state = current();
        if(state != state_) {
            state_ = state;
            step_  = 0;
            announce(state);
        }
        bool const illuminated
          = ((patterns[static_cast<std::size_t>(state)] >> (15 - step_)) & 1U) != 0;
        netLed(eth_, illuminated);
        step_ = static_cast<std::uint8_t>((step_ + 1) & 0x0f);
    }

private:
    // One bit per 100 ms slot, MSB first.
    static constexpr std::array<std::uint16_t, 5> patterns{
      0xAAAA,   // no link / initialising: fast 5 Hz blink
      0xFF00,   // link up, no address:    slow 50 % blink
      0xA000,   // IPv4:                   two quick blinks, long pause
      0xA800,   // IPv6 SLAAC:             three quick blinks, long pause
      0xAA00,   // both:                   four quick blinks
    };

    [[nodiscard]] State current() const {
        bool const haveIpv4 = eth_.host.hasIp();
        bool const haveIpv6 = eth_.host.v6HasGlobal();
        if(!eth_.ready()) { return State::noLink; }
        if(haveIpv4 && haveIpv6) { return State::both; }
        if(haveIpv6) { return State::ipv6; }
        if(haveIpv4) { return State::ipv4; }
        return State::link;
    }

    void announce(State state) const {
        switch(state) {
        case State::noLink:
#ifdef USE_CYW43
            // On the radio it is worth saying WHY: still downloading firmware,
            // still joining, or failing for a reason a user can act on. The
            // wired driver has no join phase, so it keeps the plain message.
            UC_LOG_D("net status: NO_LINK (radio {}, last join error {})",
                     std::to_underlying(eth_.status()),
                     std::to_underlying(eth_.lastJoinError()));
#else
            UC_LOG_D("net status: NO_LINK");
#endif
            break;
        case State::link: UC_LOG_D("net status: LINK (no address)"); break;
        case State::ipv4: UC_LOG_D("net status: IPV4 OK"); break;
        case State::ipv6: UC_LOG_D("net status: IPV6 SLAAC"); break;
        case State::both: UC_LOG_D("net status: IPV4 + IPV6"); break;
        }
    }

    Eth&                       eth_;
    typename Clock::time_point next_{};
    State                      state_{State::noLink};
    std::uint8_t               step_{0};
};
