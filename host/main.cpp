// The firmware's application as a Linux process: src/NetMain.hpp on kvasir_devices' FdLink. With USE_DUAL_CORE
// (wiznet_host_dual) the dual-core one: src/main.cpp on two threads (dual/Platform.hpp).
#ifdef USE_DUAL_CORE
    #include <Platform.hpp>
#else
    #include "NetMain.hpp"
#endif

#include <chip/rp_common/BootromReboot.hpp>
#include <csignal>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <unistd.h>

namespace {
Kvasir::Linux::Descriptor device{-1};
char**                    startedAs       = nullptr;
Kvasir::Net::MacAddress   hardwareAddress = NetCfg::mac;
}   // namespace

Kvasir::Net::SecretKey HW::harvestEntropy() {
    auto const key = Kvasir::Linux::randomKey();
    if(!key) {
        std::fputs("wiznet_host: the kernel gave no random numbers\n", stderr);
        std::_Exit(1);
    }
    return *key;
}

// The application never returns; SIGTERM and SIGINT end the process, as a stopped board ends: at once.
extern "C" [[noreturn]] void stopNow(int signal);

extern "C" [[noreturn]] void stopNow(int /* signal */) { std::_Exit(0); }

void platformAttach(Eth& eth) {
    eth.attach(device.get(), hardwareAddress);
#ifdef USE_DUAL_CORE
    boardLink = &eth;
#endif
}

void Kvasir::Bootrom::reboot() {
    (void)::execv("/proc/self/exe", startedAs);
    std::_Exit(1);
}

// The options host_node takes, as far as they mean something here: net_ns.py starts either.
//   --tap NAME | --fd N      the device
//   --mac ADDRESS            the node's hardware address (default: the configuration's)
//   --admin-allow PREFIX     taken and passed over: who may ask the admin port is the build's (WIZNET_ADMIN_ALLOW)
int main(int   argc,
         char* argv[]) {
    startedAs = argv;
    std::string_view tap;
    int              descriptor = -1;
    for(int index = 1; index + 1 < argc; index += 2) {
        std::string_view const option{argv[index]};
        std::string_view const value{argv[index + 1]};
        if(option == "--tap") {
            tap = value;
        } else if(option == "--fd") {
            descriptor = std::atoi(argv[index + 1]);
        } else if(option == "--mac") {
            auto const parsed = Kvasir::Net::MacAddress::fromText(value);
            if(!parsed) {
                std::fputs("wiznet_host: --mac takes aa:bb:cc:dd:ee:ff\n", stderr);
                return 2;
            }
            hardwareAddress = *parsed;
        } else if(option != "--admin-allow") {
            tap        = {};
            descriptor = -1;
            break;
        }
    }
    if((tap.empty() && descriptor < 0) || argc % 2 == 0) {
        std::fputs(
          "usage: wiznet_host (--tap NAME | --fd N) [--mac ADDRESS] [--admin-allow PREFIX]...\n",
          stderr);
        return 2;
    }
    auto opened = !tap.empty() ? Kvasir::Linux::openTap(tap) : Kvasir::Linux::adopt(descriptor);
    if(!opened) {
        std::fprintf(stderr, "wiznet_host: %s\n", std::strerror(opened.error().error));
        return 1;
    }
    device = std::move(*opened);
    (void)std::signal(SIGTERM, stopNow);
    (void)std::signal(SIGINT, stopNow);
    std::fputs("wiznet_host: up\n", stderr);
#ifdef USE_DUAL_CORE
    startCores();
#else
    HostSampler sampler;
    netMain(sampler);
#endif
}
