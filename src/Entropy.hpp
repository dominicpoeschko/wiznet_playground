#pragma once
// Entropy for the network stack's 128-bit key (kvasir/Net/Isn.hpp): the RFC 6528
// initial sequence numbers, the TCP timestamp offsets, ephemeral ports, the DNS,
// DHCP and DHCPv6 transaction ids. This is the one thing the stack cannot do for
// itself: with a constant key all of those are computable by anyone holding the
// source. Node takes the key in its constructor (main.cpp), so it is drawn when
// netMain first runs - after the Startup list has set the TRNG up.
//
// The source is the RP2350's TRNG (chip/rp_common/Trng.hpp, `Trng` in every
// Startup list in ApplicationConfig.hpp), checked samples: "a block of 192
// entropy bits" per generation (RP2350 datasheet 12.12.1), a fill in about 1.3 ms
// (test_examples 41_trng). Four fills (768 bits, ~5 ms at boot) are stirred into
// the 128-bit EntropyPool. This used to read the ring oscillator's RANDOMBIT,
// which by the datasheet's own words "does not meet the requirements of
// randomness for security systems" (RP2350 datasheet 8.3.8).

#include "ApplicationConfig.hpp"

#include <kvasir/Net/EntropyPool.hpp>

namespace HW {

[[nodiscard]] inline Kvasir::Net::SecretKey harvestEntropy() {
    Kvasir::Net::EntropyPool pool{};
    for(int word = 0; word < 12; ++word) { pool.stir(::Trng::next64()); }
    return pool.key();
}

}   // namespace HW
