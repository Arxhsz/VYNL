#pragma once
#include "hello_v2.h"
#include "packet.h"
#include "pcm.h"
#include <stdint.h>

// Runtime policy defaults. Contract §3.6: S24 is granted iff a v2 HELLO sets
// CAP_S24; §3.5: audio tags iff the lease is authenticated and CAP_AUDIO_TAG.
#ifndef VYNL_ALLOW_S24
#define VYNL_ALLOW_S24 1
#endif
#ifndef VYNL_ALLOW_AUDIO_TAG
#define VYNL_ALLOW_AUDIO_TAG 1
#endif

struct NetworkStats {
    bool taskRunning = false;
    bool ready = false, receiver = false, requested = false, streaming = false;
    bool error = false;       // transport_error: a send failed in the last 2 s.
    bool socketError = false; // Socket create/bind failed on consecutive attempts.
    int lastErrno = 0;
    uint32_t packets = 0, drops = 0, session = 0, sendFailures = 0, staleDrops = 0;
    uint32_t consecutiveSendFailures = 0;
    uint32_t socketBackpressure = 0, sendRetries = 0, recoveredSends = 0;
    uint32_t ackFailures = 0;
    uint32_t helloAgeMs = 0;
    uint32_t digitalClipSamples = 0; // Lifetime, NORMAL gain saturation.
    uint32_t clip1s = 0;             // Previous one-second window.
    uint32_t sessionStarts = 0, socketOpens = 0, ipChanges = 0;
    uint32_t maxProcessUs = 0, maxSendUs = 0; // maxProcessUs includes the audio tag.
    uint32_t tagLastUs = 0, tagMaxUs = 0;     // Per-packet HMAC cost (tagged leases).
    uint32_t outputPeak = 0;   // Last block, wire-format units.
    uint32_t outputPeak1s = 0; // Previous one-second window, wire-format units.
    int32_t gainQ15 = 32768;
    uint32_t stackFreeBytes = 0;
    uint8_t queueHighWater = 0;
    WireFormat format = WireFormat::S16LE;
    AudioMode mode = AudioMode::Normal;
    // Lease (contract §8.3 "lease").
    uint8_t ip[4] = {};
    uint16_t leasePort = 0;
    uint8_t helloVersion = 0;
    uint8_t leaseCaps = 0;
    int8_t leaseSlot = -1;
    bool authenticated = false;
    bool audioTag = false;
    // Security counters (contract §8.3 "security") and receiver-rejected events.
    HelloStats hello;
    uint32_t rejectEvents = 0;
};
bool startNetworkAudio();
NetworkStats networkSnapshot();
bool setStreaming(bool enabled);
void setAudioMode(AudioMode mode);
AudioMode cycleAudioMode();
int32_t cycleNormalGain();
// Runtime policy gates (default on, per contract). The receiver still decides
// via CAP_S24 / CAP_AUDIO_TAG in its HELLO.
void setAllowS24(bool allow);
void setAllowAudioTag(bool allow);
bool setNormalGainDb(int db); // -6, -3, 0, 3, 6
int normalGainDb(int32_t gainQ15);
uint32_t deviceBootId();
const char *audioModeName(AudioMode mode);
