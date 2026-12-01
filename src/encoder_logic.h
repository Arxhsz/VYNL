#pragma once
// Table-free quadrature decoder, safe to inline into an ISR (no flash-resident
// lookup table). value = (CLK << 1) | DT, sampled after every edge.
#include <stdint.h>

struct QuadratureDecoder {
    uint8_t previous = 3; // Pull-ups: both lines high at rest.
    int8_t partial = 0;

    // Gray position: 00->0, 01->1, 11->2, 10->3.
    static inline uint8_t position(uint8_t value) {
        const uint8_t clk = (value >> 1) & 1, dt = value & 1;
        return uint8_t((clk << 1) | (clk ^ dt));
    }

    // Returns +1 / -1 once per full quadrature cycle, else 0. Sign matches the
    // v0.13 table {0,-1,1,0,...}. A two-step jump (missed edge) is ignored.
    // Counting is re-anchored every time both lines return high, so bounce or a
    // missed edge can never leave the step boundary drifting mid-detent.
    inline int8_t update(uint8_t value) {
        value &= 3;
        const uint8_t diff = uint8_t((position(value) - position(previous)) & 3);
        previous = value;
        if (diff == 1)
            --partial;
        else if (diff == 3)
            ++partial;
        if (value != 3)
            return 0;
        const int8_t accumulated = partial;
        partial = 0;
        if (accumulated >= 2)
            return 1;
        if (accumulated <= -2)
            return -1;
        return 0;
    }
};
