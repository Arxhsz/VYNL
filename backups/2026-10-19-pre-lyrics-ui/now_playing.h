#pragma once

#include <stdint.h>

struct NowPlayingInfo {
    char title[32] = {};
    char artist[24] = {};
    uint16_t elapsedSeconds = 0;
    uint16_t durationSeconds = 0;
    bool valid = false;
};

void nowPlayingSet(const char *title, const char *artist, uint16_t elapsedSeconds,
                   uint16_t durationSeconds);
NowPlayingInfo nowPlayingSnapshot();
