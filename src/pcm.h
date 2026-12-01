#pragma once
#include <stdint.h>

enum class AudioMode : uint8_t {
    Normal,
    Raw,
    DigitalZero,
};

constexpr int32_t PCM24_MIN = -8388608;
constexpr int32_t PCM24_MAX = 8388607;
constexpr uint32_t PCM24_FULL_SCALE = 8388608U;
// 99.5 % of full scale (about -0.04 dBFS): the ADC is at, or within a hair of,
// its own clipping point. Counted before any digital gain.
constexpr uint32_t PCM24_NEAR_FULL_SCALE = 8346664U;

inline uint32_t raw24(const uint8_t *p)
{
    return uint32_t(p[0]) |
           (uint32_t(p[1]) << 8) |
           (uint32_t(p[2]) << 16);
}

inline int32_t decode24(const uint8_t *p)
{
    const uint32_t u = raw24(p);

    if (u & 0x800000U)
        return int32_t(u) - 0x1000000;

    return int32_t(u);
}

inline int16_t pcmClamp16(int32_t sample)
{
    if (sample > 32767)
        return 32767;

    if (sample < -32768)
        return -32768;

    return int16_t(sample);
}

inline int32_t applyGainQ15(int32_t sample, int32_t gainQ15, bool *clipped = nullptr) {
    int64_t scaled = int64_t(sample) * gainQ15;
    scaled = scaled >= 0 ? (scaled + (1 << 14)) >> 15 : -((-scaled + (1 << 14)) >> 15);
    const bool didClip = scaled > PCM24_MAX || scaled < PCM24_MIN;
    if (clipped)
        *clipped = didClip;
    if (scaled > PCM24_MAX)
        scaled = PCM24_MAX;
    if (scaled < PCM24_MIN)
        scaled = PCM24_MIN;
    return int32_t(scaled);
}

// Symmetric round-to-nearest conversion. The ADC noise floor already provides
// natural dither, so adding generated dither on the ESP32 would only add noise.
inline int16_t pcm16Unity(int32_t sample) {
    int32_t converted = sample >= 0 ? (sample + 128) / 256 : -((-sample + 128) / 256);
    return pcmClamp16(converted);
}

inline int16_t pcm16WithGain(int32_t sample, int32_t gainQ15, bool *clipped = nullptr) {
    return pcm16Unity(applyGainQ15(sample, gainQ15, clipped));
}

inline int16_t pcmForMode(int32_t sample, AudioMode mode, int32_t normalGainQ15,
                          bool *clipped = nullptr) {
    if (clipped)
        *clipped = false;
    switch (mode) {
    case AudioMode::Normal:
        return pcm16WithGain(sample, normalGainQ15, clipped);
    case AudioMode::Raw:
        return pcm16Unity(sample);
    case AudioMode::DigitalZero:
        return 0;
    }
    return 0;
}

inline int32_t pcmClamp24(int32_t sample) {
    return sample > PCM24_MAX ? PCM24_MAX : sample < PCM24_MIN ? PCM24_MIN : sample;
}

// 24-bit transport path (wire format 2). RAW is the decoded ADC word itself;
// NORMAL uses the same Q15 gain and 24-bit saturation as the S16 path.
inline int32_t pcm24ForMode(int32_t sample, AudioMode mode, int32_t normalGainQ15,
                            bool *clipped = nullptr) {
    if (clipped)
        *clipped = false;
    switch (mode) {
    case AudioMode::Normal:
        return applyGainQ15(sample, normalGainQ15, clipped);
    case AudioMode::Raw:
        return pcmClamp24(sample);
    case AudioMode::DigitalZero:
        return 0;
    }
    return 0;
}
