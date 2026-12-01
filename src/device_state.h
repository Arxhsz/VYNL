#pragma once
// One definition of "what is VYNL doing right now". The OLED Status screen,
// the status LED and /api/status all derive from deriveFirmwareState().
// The pure part (above the runtime section) is host-tested.
#include <stddef.h>
#include <stdint.h>

// Contract §1.3, first match wins.
enum class FirmwareState : uint8_t {
    Error,          // I2S not running, or the sender task failed.
    WifiSetup,      // WiFiManager portal (VYNL-Setup) active.
    WifiConnecting, // Wi-Fi never connected since boot.
    WifiLost,       // Wi-Fi was connected, now is not.
    Streaming,      // Sending audio to the lease holder.
    StreamPaused,   // Stream requested, receiver lease expired.
    ReceiverReady,  // Receiver lease held, stream not requested.
    Idle,           // Connected, no receiver.
};

struct StateInputs {
    bool audioRunning = false;
    bool networkTaskRunning = false;
    bool portalActive = false;
    bool wifiConnected = false;
    bool wifiEverConnected = false;
    bool receiver = false;
    bool requested = false;
    bool streaming = false;
};

inline FirmwareState deriveFirmwareState(const StateInputs &in) {
    if (!in.audioRunning || !in.networkTaskRunning)
        return FirmwareState::Error;
    if (in.portalActive)
        return FirmwareState::WifiSetup;
    if (!in.wifiConnected)
        return in.wifiEverConnected ? FirmwareState::WifiLost : FirmwareState::WifiConnecting;
    if (in.streaming)
        return FirmwareState::Streaming;
    if (in.requested && !in.receiver)
        return FirmwareState::StreamPaused;
    if (in.receiver)
        return FirmwareState::ReceiverReady;
    return FirmwareState::Idle;
}

// /api/status "state" and the first token of the Serial NET line.
inline const char *firmwareStateName(FirmwareState state) {
    switch (state) {
    case FirmwareState::Error: return "error";
    case FirmwareState::WifiSetup: return "wifi_setup";
    case FirmwareState::WifiConnecting: return "wifi_connecting";
    case FirmwareState::WifiLost: return "wifi_lost";
    case FirmwareState::Streaming: return "streaming";
    case FirmwareState::StreamPaused: return "stream_paused";
    case FirmwareState::ReceiverReady: return "receiver_ready";
    case FirmwareState::Idle: return "idle";
    }
    return "error";
}

// OLED text (contract §1.3 column), at most 20 characters.
inline const char *firmwareStateLabel(FirmwareState state) {
    switch (state) {
    case FirmwareState::Error: return "ERROR";
    case FirmwareState::WifiSetup: return "AP: VYNL-Setup";
    case FirmwareState::WifiConnecting: return "WIFI...";
    case FirmwareState::WifiLost: return "WIFI LOST";
    case FirmwareState::Streaming: return "STREAMING";
    case FirmwareState::StreamPaused: return "PAUSED NO RX";
    case FirmwareState::ReceiverReady: return "RECEIVER FOUND";
    case FirmwareState::Idle: return "IDLE";
    }
    return "ERROR";
}

// Wi-Fi watchdog. Arduino's auto-reconnect only retries "reconnectable"
// disconnect reasons; AUTH_FAIL/ASSOC_FAIL leave WL_CONNECT_FAILED forever and
// WL_IDLE_STATUS (associated, no DHCP lease) is never retried. Any status other
// than connected, held for intervalMs, triggers a reconnect attempt.
struct WifiWatch {
    bool down = false;
    uint32_t downSinceMs = 0;
    uint32_t lastAttemptMs = 0;
    uint32_t attempts = 0; // Lifetime count.
};

inline bool wifiReconnectDue(WifiWatch &w, bool connected, bool portalActive, uint32_t nowMs,
                             uint32_t intervalMs) {
    if (connected || portalActive) {
        w.down = false;
        return false;
    }
    if (!w.down) {
        // Give the driver's own auto-reconnect a full interval first.
        w.down = true;
        w.downSinceMs = nowMs;
        w.lastAttemptMs = nowMs;
        return false;
    }
    if (nowMs - w.lastAttemptMs < intervalMs)
        return false;
    w.lastAttemptMs = nowMs;
    ++w.attempts;
    return true;
}

// ---- Runtime store (firmware only; loop task writes, API reads) -------------
struct DeviceHealth {
    uint32_t loopStackFreeBytes = 0;
    uint32_t wifiReconnectAttempts = 0;
    uint32_t wifiDisconnects = 0;
    uint8_t lastDisconnectReason = 0;
    float packetsPerSecond = 0; // Last one-second window.
};
void deviceStatePublish(FirmwareState state, const DeviceHealth &health);
FirmwareState deviceState();
DeviceHealth deviceHealth();
