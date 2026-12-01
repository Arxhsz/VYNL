#pragma once
// Pure per-second input diagnostics. The capture task calls add() for every
// sample (integer-only work) and finishWindow() once per second.
#include "pcm.h"
#include <math.h>
#include <stddef.h>
#include <stdint.h>

struct AudioWindow {
    uint32_t frames = 0;
    uint32_t peak[2] = {};
    uint64_t squares[2] = {}; // <= 48k * 2^46 per second: no overflow.
    int64_t sum[2] = {};
    uint32_t nearFullScale = 0;

    // ch is 0 (left) or 1 (right); magnitude is |value| precomputed by caller.
    inline void add(unsigned ch, int32_t value, uint32_t magnitude) {
        if (magnitude > peak[ch])
            peak[ch] = magnitude;
        squares[ch] += uint64_t(int64_t(value) * int64_t(value));
        sum[ch] += value;
        nearFullScale += magnitude >= PCM24_NEAR_FULL_SCALE;
    }
    inline void reset() { *this = AudioWindow(); }
};

struct AudioWindowResult {
    uint32_t frames = 0;
    uint32_t peak[2] = {};
    float rms[2] = {};
    int32_t dc[2] = {}; // Mean sample value, 24-bit counts.
    uint32_t nearFullScale = 0;
};

inline AudioWindowResult finishWindow(const AudioWindow &w) {
    AudioWindowResult r;
    r.frames = w.frames;
    r.nearFullScale = w.nearFullScale;
    for (unsigned ch = 0; ch < 2; ++ch) {
        r.peak[ch] = w.peak[ch];
        if (w.frames) {
            r.rms[ch] = float(sqrt(double(w.squares[ch]) / double(w.frames)));
            r.dc[ch] = int32_t(w.sum[ch] / int64_t(w.frames));
        }
    }
    return r;
}

// Contract §7.2: 8388608 counts = 0 dBFS; silence reports -120.0 dBFS.
constexpr float DBFS_FLOOR = -120.0f;
constexpr float BALANCE_MIN_RMS = 100.0f; // Below this, balance_db is null.

inline float dbfs24(double magnitude) {
    if (!(magnitude > 0.0))
        return DBFS_FLOOR;
    const double db = 20.0 * log10(magnitude / double(PCM24_FULL_SCALE));
    if (db < DBFS_FLOOR)
        return DBFS_FLOOR;
    return db > 0.0 ? 0.0f : float(db);
}

// Headroom = -max(peak dBFS): positive dB below full scale (120 for silence).
inline float headroomDb(uint32_t peak) { return -dbfs24(double(peak)); }

// Left/right RMS balance in dB (positive = left louder). False (JSON null)
// if either channel is below 100 counts RMS: a ratio of noise is meaningless.
inline bool balanceDb(float rmsLeft, float rmsRight, float *out) {
    if (!(rmsLeft >= BALANCE_MIN_RMS) || !(rmsRight >= BALANCE_MIN_RMS))
        return false;
    *out = float(20.0 * log10(double(rmsLeft) / double(rmsRight)));
    return true;
}

inline float gainQ15ToDb(int32_t gainQ15) {
    return gainQ15 > 0 ? float(20.0 * log10(double(gainQ15) / 32768.0)) : -120.0f;
}
