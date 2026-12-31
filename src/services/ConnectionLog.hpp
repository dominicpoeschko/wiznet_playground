#pragma once
// The "connected from" line every TCP service wants on accept, once.
//
//   port_.service([&](auto& conn) { ... }, on_connect(port_));
//
// It is a hook and not something the pool logs itself because the library
// reports and the application logs - the same split Kvasir::Net::UdpPort keeps -
// and because the port number in the line is the one thing each service
// wants to see differently.
//
// A struct rather than a lambda: with logging compiled out (`release`) a
// lambda's capture is unused and warns, and the twelve targets must be clean.

#include <cstdint>
#include <uc_log/uc_log.hpp>

struct ConnectionLog {
    std::uint16_t number;

    void operator()([[maybe_unused]] auto& conn) const {
        UC_LOG_D("TCP[{}] connected from {}:{}", number, conn.remoteIp(), conn.remotePort());
    }
};

template<typename Port>
[[nodiscard]] ConnectionLog onConnect(Port const& port) {
    return ConnectionLog{.number = port.number()};
}
