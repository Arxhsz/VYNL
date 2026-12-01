// Firmware state derivation, Wi-Fi watchdog, rollover-safe timers, encoder
// decoding and local now-playing progress.
#include "device_state.h"
#include "encoder_logic.h"
#include "now_playing.h"
#include "timing.h"

#include <cassert>
#include <cstring>

namespace {
StateInputs healthy() {
    StateInputs in;
    in.audioRunning = true;
    in.networkTaskRunning = true;
    in.wifiConnected = true;
    in.wifiEverConnected = true;
    return in;
}

// Contract §1.3 table, first match wins.
void stateTests() {
    StateInputs in = healthy();
    assert(deriveFirmwareState(in) == FirmwareState::Idle);
    in.receiver = true;
    assert(deriveFirmwareState(in) == FirmwareState::ReceiverReady);
    in.requested = true;
    in.streaming = true;
    assert(deriveFirmwareState(in) == FirmwareState::Streaming);
    in.receiver = false; // Lease expired while requested.
    in.streaming = false;
    assert(deriveFirmwareState(in) == FirmwareState::StreamPaused);
    in.wifiConnected = false;
    assert(deriveFirmwareState(in) == FirmwareState::WifiLost);
    in.wifiEverConnected = false;
    assert(deriveFirmwareState(in) == FirmwareState::WifiConnecting);
    in.portalActive = true;
    assert(deriveFirmwareState(in) == FirmwareState::WifiSetup);
    in.audioRunning = false;
    assert(deriveFirmwareState(in) == FirmwareState::Error); // I2S failure dominates.
    in = healthy();
    in.networkTaskRunning = false;
    assert(deriveFirmwareState(in) == FirmwareState::Error);

    const FirmwareState all[] = {FirmwareState::Error,         FirmwareState::WifiSetup,
                                 FirmwareState::WifiConnecting, FirmwareState::WifiLost,
                                 FirmwareState::Streaming,     FirmwareState::StreamPaused,
                                 FirmwareState::ReceiverReady, FirmwareState::Idle};
    const char *names[] = {"error",     "wifi_setup",    "wifi_connecting", "wifi_lost",
                           "streaming", "stream_paused", "receiver_ready",  "idle"};
    const char *labels[] = {"ERROR",     "AP: VYNL-Setup", "WIFI...",        "WIFI LOST",
                            "STREAMING", "PAUSED NO RX",   "RECEIVER FOUND", "IDLE"};
    for (size_t i = 0; i < 8; ++i) {
        assert(strcmp(firmwareStateName(all[i]), names[i]) == 0);
        assert(strcmp(firmwareStateLabel(all[i]), labels[i]) == 0);
        assert(strlen(firmwareStateLabel(all[i])) <= 20);
    }
}

void wifiTests() {
    WifiWatch w;
    assert(!wifiReconnectDue(w, true, false, 1000, 10000));
    assert(!wifiReconnectDue(w, false, false, 2000, 10000)); // Grace interval starts.
    assert(!wifiReconnectDue(w, false, false, 11999, 10000));
    assert(wifiReconnectDue(w, false, false, 12000, 10000) && w.attempts == 1);
    assert(!wifiReconnectDue(w, false, false, 12001, 10000));
    assert(wifiReconnectDue(w, false, false, 22000, 10000) && w.attempts == 2);
    assert(!wifiReconnectDue(w, false, true, 40000, 10000)); // Portal owns association.
    assert(!w.down);
    // Across the millis() rollover.
    WifiWatch r;
    assert(!wifiReconnectDue(r, false, false, 0xFFFFF000u, 10000));
    assert(!wifiReconnectDue(r, false, false, 0x00000100u, 10000));
    assert(wifiReconnectDue(r, false, false, 0xFFFFF000u + 10000u, 10000));
}

void deadlineTests() {
    Deadline d;
    // Never armed: inactive at any uptime (old idiom was active from 24.8 days).
    assert(!d.active(0) && !d.active(0x80000001u) && !d.active(0xFFFFFFFFu));
    d.arm(100, 2000);
    assert(d.active(100) && d.active(2099) && d.remaining(2099) == 1);
    assert(!d.active(2100) && !d.armed);
    assert(!d.active(100)); // Expired timers stay expired.
    d.arm(0xFFFFFF00u, 1000); // Spans rollover.
    assert(d.active(0xFFFFFFFFu) && d.active(0x00000200u) && !d.active(0x000002E8u));
}

void encoderTests() {
    // Every single-edge transition has the same sign as the v0.13 ISR table.
    const int8_t v013[16] = {0, -1, 1, 0, 1, 0, 0, -1, -1, 0, 0, 1, 0, 1, -1, 0};
    for (uint8_t from = 0; from < 4; ++from)
        for (uint8_t to = 0; to < 4; ++to) {
            QuadratureDecoder q;
            q.previous = from;
            q.update(to);
            if (to != 3) // Returning to rest re-anchors (clears) the partial count.
                assert(q.partial == v013[(from << 2) | to]);
        }
    // Full cycles from rest (11): 11 -> 01 -> 00 -> 10 -> 11 is +1 (table: +1 each).
    QuadratureDecoder q;
    int steps = 0;
    const uint8_t cw[] = {1, 0, 2, 3};
    for (int detent = 0; detent < 5; ++detent)
        for (uint8_t v : cw)
            steps += q.update(v);
    assert(steps == 5);
    const uint8_t ccw[] = {2, 0, 1, 3};
    for (int detent = 0; detent < 3; ++detent)
        for (uint8_t v : ccw)
            steps += q.update(v);
    assert(steps == 2);
    // Contact bounce at rest produces nothing.
    QuadratureDecoder b;
    int bounce = 0;
    for (int i = 0; i < 20; ++i)
        bounce += b.update(i & 1 ? 3 : 1);
    assert(bounce == 0);
    // Bounce mid-rotation still yields exactly one step.
    QuadratureDecoder m;
    int mid = 0;
    const uint8_t noisy[] = {1, 3, 1, 0, 1, 0, 2, 0, 2, 3};
    for (uint8_t v : noisy)
        mid += m.update(v);
    assert(mid == 1);
    // A missed edge (two-position jump) loses at most that detent and never
    // desynchronises the following ones.
    QuadratureDecoder j;
    int jumped = 0;
    const uint8_t skip[] = {1, 2, 3}; // 00 missed.
    for (uint8_t v : skip)
        jumped += j.update(v);
    assert(jumped == 1); // 11->01 (+1), 01->10 ignored, 10->11 (+1): partial 2.
    for (int detent = 0; detent < 4; ++detent)
        for (uint8_t v : cw)
            jumped += j.update(v);
    assert(jumped == 5);
}

void nowPlayingTests() {
    // §5: shown_ms = position + (playing ? now - anchor : 0), clamped to duration.
    NowPlayingInfo t;
    t.valid = true;
    t.positionMs = 30000;
    t.durationSeconds = 200;
    t.anchorMs = 5000;
    t.playing = true;
    assert(nowPlayingPositionAt(t, 5000) == 30000);
    assert(nowPlayingPositionAt(t, 15000) == 40000);
    assert(nowPlayingPositionAt(t, 5000 + 1000000) == 200000); // Capped at duration.
    t.playing = false;
    assert(nowPlayingPositionAt(t, 60000) == 30000);
    assert(!nowPlayingExpired(t, 5000 + 3600000)); // Paused never expires.
    t.playing = true;
    assert(!nowPlayingExpired(t, 5000 + 59999) && nowPlayingExpired(t, 5000 + 60000));
    t.durationSeconds = 0; // Unknown duration: keeps counting.
    assert(nowPlayingPositionAt(t, 5000 + 400000) == 430000);
    t.anchorMs = 0xFFFFFC18u; // 1 s before rollover.
    assert(nowPlayingPositionAt(t, 0x000007D0u) == 33000);
    t.positionMs = 0xFFFFFF00u; // Saturates instead of wrapping.
    assert(nowPlayingPositionAt(t, 0x000007D0u) == 0xFFFFFFFFu);
}
} // namespace

int main() {
    stateTests();
    wifiTests();
    deadlineTests();
    encoderTests();
    nowPlayingTests();
}
