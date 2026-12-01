#pragma once
// millis()-rollover-safe one-shot timers. The previous `int32_t(deadline - now) > 0`
// idiom treats a never-armed deadline of 0 as "active" once uptime passes
// 2^31 ms (24.8 days), and keeps it active until 49.7 days.
#include <stdint.h>

struct Deadline {
    uint32_t startMs = 0;
    uint32_t durationMs = 0;
    bool armed = false;

    void arm(uint32_t nowMs, uint32_t duration) {
        startMs = nowMs;
        durationMs = duration;
        armed = true;
    }
    void cancel() { armed = false; }
    // Disarms itself on expiry, so a stale timer can never wrap back to active.
    bool active(uint32_t nowMs) {
        if (!armed)
            return false;
        if (nowMs - startMs < durationMs)
            return true;
        armed = false;
        return false;
    }
    // Remaining ms; only meaningful after active() returned true.
    uint32_t remaining(uint32_t nowMs) const {
        const uint32_t elapsed = nowMs - startMs;
        return elapsed < durationMs ? durationMs - elapsed : 0;
    }
};
