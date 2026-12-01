// Per-second input diagnostics: peak, RMS, DC, near-full-scale, headroom, balance.
#include "diag_math.h"

#include <cassert>
#include <cmath>

namespace {
bool near(double a, double b, double tolerance) { return std::fabs(a - b) <= tolerance; }

void feed(AudioWindow &w, const int32_t *interleaved, size_t frames) {
    for (size_t i = 0; i < frames * 2; ++i) {
        const int32_t v = interleaved[i];
        w.add(i & 1, v, v < 0 ? uint32_t(-int64_t(v)) : uint32_t(v));
    }
    w.frames += uint32_t(frames);
}
} // namespace

int main() {
    constexpr double pi = 3.14159265358979323846;
    // One second of 1 kHz: left -6 dBFS sine + DC 1000, right -12 dBFS sine.
    AudioWindow w;
    int32_t block[480];
    const double aLeft = 0.5 * 8388607, aRight = 0.25 * 8388607;
    for (int b = 0; b < 200; ++b) {
        for (int f = 0; f < 240; ++f) {
            const double phase = 2 * pi * 1000.0 * (b * 240 + f) / 48000.0;
            block[f * 2] = int32_t(std::lround(std::sin(phase) * aLeft)) + 1000;
            block[f * 2 + 1] = int32_t(std::lround(std::sin(phase) * aRight));
        }
        feed(w, block, 240);
    }
    const AudioWindowResult r = finishWindow(w);
    assert(r.frames == 48000);
    assert(near(r.dc[0], 1000, 1) && near(r.dc[1], 0, 1));
    assert(near(r.peak[0], aLeft + 1000, 2) && near(r.peak[1], aRight, 2));
    // RMS includes the DC term for the left channel.
    assert(near(r.rms[0], std::sqrt(aLeft * aLeft / 2 + 1e6), 2));
    assert(near(r.rms[1], aRight / std::sqrt(2.0), 2));
    assert(r.nearFullScale == 0);
    float balance = 0;
    assert(balanceDb(r.rms[0], r.rms[1], &balance));
    assert(near(balance, 6.02, 0.05));
    assert(!balanceDb(0.0f, r.rms[1], &balance));
    assert(!balanceDb(r.rms[0], 0.0f, &balance));

    // Headroom from peak.
    assert(near(headroomDb(4194304), 6.02, 0.01));
    assert(headroomDb(8388608) == 0.0f && headroomDb(9000000) == 0.0f);
    assert(headroomDb(0) == 120.0f && dbfs24(0) == -120.0f); // Contract silence floor.
    assert(near(dbfs24(838861), -20.0, 0.01));
    assert(dbfs24(1e-9) == -120.0f && dbfs24(9e6) == 0.0f);
    assert(!balanceDb(99.0f, 5000.0f, &balance) && balanceDb(100.0f, 100.0f, &balance));
    assert(balance == 0.0f);
    assert(near(gainQ15ToDb(32768), 0.0, 1e-6) && near(gainQ15ToDb(65536), 6.02, 0.01));
    assert(near(gainQ15ToDb(46341), 3.01, 0.01) && near(gainQ15ToDb(16423), -6.0, 0.02));

    // Near-full-scale counts each sample at or above 99.5 % of full scale.
    AudioWindow clip;
    const int32_t loud[] = {PCM24_MAX, PCM24_MIN, int32_t(PCM24_NEAR_FULL_SCALE),
                            -int32_t(PCM24_NEAR_FULL_SCALE) + 1, 0, 1};
    feed(clip, loud, 3);
    const AudioWindowResult c = finishWindow(clip);
    assert(c.nearFullScale == 3);
    assert(c.peak[0] == 8388607 && c.peak[1] == 8388608);
    // Negative DC: int64 accumulation and truncating mean.
    assert(c.dc[1] == int32_t((int64_t(PCM24_MIN) - int64_t(PCM24_NEAR_FULL_SCALE) + 1 + 1) / 3));

    // Worst-case accumulators stay exact (full-scale square wave, 1.1 s).
    AudioWindow worst;
    int32_t fs[480];
    for (int i = 0; i < 480; ++i)
        fs[i] = PCM24_MIN;
    for (int b = 0; b < 220; ++b)
        feed(worst, fs, 240);
    const AudioWindowResult wr = finishWindow(worst);
    assert(wr.dc[0] == PCM24_MIN && near(wr.rms[0], 8388608.0, 1.0));

    // Empty window is all zeros, no division by zero.
    const AudioWindowResult e = finishWindow(AudioWindow());
    assert(e.frames == 0 && e.rms[0] == 0 && e.dc[0] == 0);
}
