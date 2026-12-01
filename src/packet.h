#pragma once
// Pure VYNL audio-packet encoding. No Arduino/FreeRTOS dependencies so the
// exact wire bytes can be verified by host tests (test/host/packet_test.cpp).
#include "pcm.h"
#include <stddef.h>
#include <stdint.h>
#include <string.h>

// Wire format code, header byte 6. S16LE is the protocol-v1 default. S24LE is
// only sent after a receiver advertises support (see selectWireFormat()).
enum class WireFormat : uint8_t {
    S16LE = 1,
    S24LE = 2,
};

constexpr size_t VYNL_HEADER_SIZE = 24;
constexpr uint8_t VYNL_PROTOCOL_VERSION = 1;
constexpr uint8_t VYNL_CHANNELS = 2;

constexpr size_t wireBytesPerSample(WireFormat format) {
    return format == WireFormat::S24LE ? 3 : 2;
}
constexpr size_t wirePayloadBytes(WireFormat format, size_t frames) {
    return frames * VYNL_CHANNELS * wireBytesPerSample(format);
}
inline const char *wireFormatName(WireFormat format) {
    return format == WireFormat::S24LE ? "S24LE" : "S16LE";
}

inline void putBE16(uint8_t *p, uint16_t value) {
    p[0] = uint8_t(value >> 8);
    p[1] = uint8_t(value);
}
inline void putBE32(uint8_t *p, uint32_t value) {
    putBE16(p, uint16_t(value >> 16));
    putBE16(p + 2, uint16_t(value));
}
inline uint16_t getBE16(const uint8_t *p) { return uint16_t((uint16_t(p[0]) << 8) | p[1]); }
inline uint32_t getBE32(const uint8_t *p) {
    return (uint32_t(p[0]) << 24) | (uint32_t(p[1]) << 16) | (uint32_t(p[2]) << 8) |
           uint32_t(p[3]);
}

constexpr uint16_t PKT_FLAG_TAG = 0x0001; // v2: 8-byte audio tag trailer present.
constexpr size_t AUDIO_TAG_BYTES = 8;

// version: the lease's HELLO version (1 or 2). v1 always has flags = 0.
inline void writeAudioHeader(uint8_t *p, uint8_t version, WireFormat format, uint32_t session,
                             uint32_t sequence, uint32_t sampleRate, uint16_t frames,
                             uint16_t flags = 0) {
    memcpy(p, "VYNL", 4);
    p[4] = version;
    p[5] = VYNL_CHANNELS;
    p[6] = uint8_t(format);
    p[7] = uint8_t(VYNL_HEADER_SIZE);
    putBE32(p + 8, session);
    putBE32(p + 12, sequence);
    putBE32(p + 16, sampleRate);
    putBE16(p + 20, frames);
    putBE16(p + 22, flags);
}

inline void putS16LE(uint8_t *p, int16_t sample) {
    const uint16_t u = uint16_t(sample);
    p[0] = uint8_t(u);
    p[1] = uint8_t(u >> 8);
}
inline void putS24LE(uint8_t *p, int32_t sample) {
    const uint32_t u = uint32_t(sample);
    p[0] = uint8_t(u);
    p[1] = uint8_t(u >> 8);
    p[2] = uint8_t(u >> 16);
}

struct EncodeResult {
    uint32_t peak = 0;    // Output magnitude in the wire format's own units.
    uint32_t clipped = 0; // Samples saturated by NORMAL digital gain.
};

// Encodes interleaved signed 24-bit samples into the payload. Returns bytes written.
inline size_t encodeAudioPayload(const int32_t *samples, size_t sampleCount,
                                 WireFormat format, AudioMode mode, int32_t gainQ15,
                                 uint8_t *out, EncodeResult &result) {
    result = EncodeResult();
    const size_t bytes = sampleCount * wireBytesPerSample(format);
    if (mode == AudioMode::DigitalZero) {
        memset(out, 0, bytes);
        return bytes;
    }
    uint32_t peak = 0, clippedCount = 0;
    if (format == WireFormat::S24LE) {
        for (size_t i = 0; i < sampleCount; ++i) {
            bool clipped = false;
            const int32_t value = pcm24ForMode(samples[i], mode, gainQ15, &clipped);
            clippedCount += clipped;
            const uint32_t magnitude = value < 0 ? uint32_t(-int64_t(value)) : uint32_t(value);
            if (magnitude > peak)
                peak = magnitude;
            putS24LE(out + i * 3, value);
        }
    } else {
        for (size_t i = 0; i < sampleCount; ++i) {
            bool clipped = false;
            const int16_t value = pcmForMode(samples[i], mode, gainQ15, &clipped);
            clippedCount += clipped;
            const uint32_t magnitude = value < 0 ? uint32_t(-int32_t(value)) : uint32_t(value);
            if (magnitude > peak)
                peak = magnitude;
            putS16LE(out + i * 2, value);
        }
    }
    result.peak = peak;
    result.clipped = clippedCount;
    return bytes;
}
