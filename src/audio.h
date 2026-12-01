#pragma once
#include "config.h"
#include <freertos/FreeRTOS.h>
#include <freertos/queue.h>

struct AudioBlock {
    uint32_t sequence;
    uint32_t capturedMs;
    int32_t samples[AUDIO_FRAMES * 2]; // Signed 24-bit values remain intact here.
};
struct AudioStats {
    bool running = false;
    uint64_t frames = 0;
    uint32_t errors = 0, timeouts = 0, overflows = 0, queueDrops = 0;
    uint32_t maxBlockUs = 0;
    uint32_t stackFreeBytes = 0; // ESP-IDF high-water mark is in bytes.
    // One-second window, published together (see diag_math.h).
    uint32_t peak[2] = {}, raw[2] = {};
    float fps = 0, rms[2] = {};
    int32_t dc[2] = {};            // Mean over the window, 24-bit counts.
    uint32_t nearFullScale1s = 0;  // Samples >= PCM24_NEAR_FULL_SCALE in the window.
    uint64_t nearFullScaleTotal = 0;
    uint32_t level[2] = {}; // Recent 5 ms block peak for UI/LED animation only.
    int32_t decoded[2] = {};
    uint8_t preview[48] = {}; // Eight consecutive stereo frames for alignment diagnosis.
};
// The PCM1808 is clocked continuously from boot. v0.13's resyncPCM1808()
// (halt SCKI on stream start) was retired in v0.14.0: on the real module the
// restart produced a transient and then held DOUT low.
bool startPCM1808();
AudioStats audioSnapshot();
QueueHandle_t audioQueue();
