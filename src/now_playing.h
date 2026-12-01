#pragma once

#include <stdint.h>

// Contract §5. Title/artist are stored sanitized to printable ASCII.
constexpr uint32_t NOW_PLAYING_TTL_MS = 60000;

struct NowPlayingInfo {
    char title[96] = {};
    char artist[64] = {};
    uint32_t positionMs = 0;      // Position of the audible audio at anchorMs.
    uint32_t anchorMs = 0;        // millis() when the POST arrived.
    uint16_t durationSeconds = 0; // 0 = unknown.
    bool playing = true;          // false freezes the clock.
    bool valid = false;
};

void nowPlayingSet(const char *title, const char *artist, uint32_t positionMs,
                   uint16_t durationSeconds, bool playing, uint32_t nowMs);
void nowPlayingClear();
// Applies the TTL (invalid after 60 s without an update while playing).
NowPlayingInfo nowPlayingSnapshot(uint32_t nowMs);

// shown_ms = position + (playing ? now - anchor : 0), clamped to duration.
inline uint32_t nowPlayingPositionAt(const NowPlayingInfo &info, uint32_t nowMs) {
    uint64_t shown = info.positionMs;
    if (info.playing)
        shown += nowMs - info.anchorMs;
    if (info.durationSeconds && shown > uint64_t(info.durationSeconds) * 1000)
        shown = uint64_t(info.durationSeconds) * 1000;
    return shown > 0xFFFFFFFFull ? 0xFFFFFFFFu : uint32_t(shown);
}

inline bool nowPlayingExpired(const NowPlayingInfo &info, uint32_t nowMs) {
    return info.valid && info.playing && nowMs - info.anchorMs >= NOW_PLAYING_TTL_MS;
}
