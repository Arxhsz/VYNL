#include "pcm.h"

#include <algorithm>
#include <cassert>
#include <cmath>
#include <cstdint>

int main() {
    constexpr int32_t unityGainQ15 = 32768;
    bool clipped = true;
    for (AudioMode mode : {AudioMode::Normal, AudioMode::Raw, AudioMode::DigitalZero})
        assert(pcmForMode(0, mode, unityGainQ15, &clipped) == 0 && !clipped);

    // NORMAL at its default 0 dB is bit-for-bit identical to RAW.
    for (int32_t sample = PCM24_MIN; sample <= PCM24_MAX; sample += 7919)
        assert(pcmForMode(sample, AudioMode::Normal, unityGainQ15) ==
               pcmForMode(sample, AudioMode::Raw, 1));

    constexpr double pi = 3.14159265358979323846;
    int32_t lowPeak = 0;
    int32_t fullPeak = 0;
    int64_t leftSum = 0;
    int64_t rightSum = 0;
    for (int frame = 0; frame < 480; ++frame) {
        const double phase = 2.0 * pi * 1000.0 * frame / 48000.0;
        const int32_t low = int32_t(std::lround(std::sin(phase) * PCM24_MAX * 0.01));
        const int32_t full = int32_t(std::lround(std::sin(phase) * PCM24_MAX));
        const int16_t left = pcmForMode(low, AudioMode::Raw, unityGainQ15);
        const int16_t right = pcmForMode(-low, AudioMode::Normal, unityGainQ15);
        const int16_t full16 = pcmForMode(full, AudioMode::Raw, unityGainQ15);
        lowPeak = std::max(lowPeak, std::abs(int32_t(left)));
        fullPeak = std::max(fullPeak, std::abs(int32_t(full16)));
        leftSum += left;
        rightSum += right;
        assert(left == -right);
    }
    assert(lowPeak >= 327 && lowPeak <= 328);
    assert(fullPeak == 32768);
    assert(std::abs(leftSum) <= 1 && std::abs(rightSum) <= 1);

    // A transient clips only when a deliberately super-unity gain is requested.
    clipped = false;
    assert(pcmForMode(PCM24_MAX, AudioMode::Normal, 65536, &clipped) == 32767);
    assert(clipped);
    clipped = true;
    assert(pcmForMode(PCM24_MAX, AudioMode::Raw, 65536, &clipped) == 32767);
    assert(!clipped);


    // DIGITAL_ZERO ignores even full-scale and alternating broadband-like samples.
    uint32_t state = 0x12345678;
    for (int i = 0; i < 10000; ++i) {
        state = state * 1664525U + 1013904223U;
        const int32_t sample = int32_t(state & 0x00ffffffU) - 0x00800000;
        assert(pcmForMode(sample, AudioMode::DigitalZero, unityGainQ15) == 0);
    }
}
