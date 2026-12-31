#pragma once
// What the board's DMA had to give up since boot: counters of the chip package that belong to no link driver, so
// neither `drv.` nor `net.` has them. A channel that hits a bus error halts; its driver fails the transfer or starts
// its stream again and goes on, and nothing else says so. On no healthy board does one of them move.
//
// Each platform (<Platform.hpp>) defines boardHealth(); NetMetrics.hpp puts the values on the admin port, the
// diagnostics page and, when one moves, into the log.

#include <array>
#include <cstdint>
#include <kvasir/Net/CounterFields.hpp>

struct BoardHealth {
    std::uint32_t dmaBusErrors{};
    std::uint32_t adcBusErrors{};

    static constexpr auto fields() {
        using F = Kvasir::Net::CounterField<BoardHealth>;
        return std::array{
          F{"dma_bus_errors",
            &BoardHealth::dmaBusErrors,
            "a DMA transfer (the link's bus, the ADC) ended in a bus error"             },
          F{"adc_bus_errors",
            &BoardHealth::adcBusErrors,
            "an ADC buffer was dropped for one (it counts under dma_bus_errors as well)"},
        };
    }
};

[[nodiscard]] inline BoardHealth boardHealth();
