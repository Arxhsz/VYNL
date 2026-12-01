#include "now_playing.h"
#include "text_sanitize.h"

#include <cstring>
#include <freertos/FreeRTOS.h>

namespace {
portMUX_TYPE mux = portMUX_INITIALIZER_UNLOCKED;
NowPlayingInfo current;
} // namespace

void nowPlayingSet(const char *title, const char *artist, uint32_t positionMs,
                   uint16_t durationSeconds, bool playing, uint32_t nowMs) {
    // Sanitize outside the critical section; only the copy is locked.
    NowPlayingInfo next;
    sanitizeToAscii(title, next.title, sizeof(next.title));
    sanitizeToAscii(artist, next.artist, sizeof(next.artist));
    next.positionMs = positionMs;
    next.anchorMs = nowMs;
    next.durationSeconds = durationSeconds;
    next.playing = playing;
    next.valid = next.title[0] != '\0';
    portENTER_CRITICAL(&mux);
    current = next;
    portEXIT_CRITICAL(&mux);
}

void nowPlayingClear() {
    portENTER_CRITICAL(&mux);
    current = NowPlayingInfo();
    portEXIT_CRITICAL(&mux);
}

NowPlayingInfo nowPlayingSnapshot(uint32_t nowMs) {
    portENTER_CRITICAL(&mux);
    if (nowPlayingExpired(current, nowMs))
        current.valid = false;
    NowPlayingInfo result = current;
    portEXIT_CRITICAL(&mux);
    return result;
}
