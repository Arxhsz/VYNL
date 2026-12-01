#pragma once

#include "device_state.h"
#include <stdint.h>

enum class LedState : uint8_t {
    PoweringOn,
    WifiConnecting,
    SetupPortal,
    WifiDisconnected,
    WifiConnected,
    ReceiverReady,
    Streaming,
    CriticalError, // I2S or task failure: red double blink.
    Off,
};

struct LedOutputState {
    // Commanded levels are firmware state. Pin levels are electrical readback.
    bool red = false;
    bool blue = false;
    bool redPin = false;
    bool bluePin = false;
};

// Single mapping from the firmware state; the LED never derives state itself.
LedState ledStateFor(FirmwareState state);

bool ledBegin();
void ledSetState(LedState state);
void ledSetAudioLevel(uint8_t level);
void ledNotifyReceiverFound();
void ledNotifyStreamStarted();
void ledNotifyStreamStopped();
void ledNotifyError();
void ledStartSelfTest();
void ledShowPurple(uint32_t durationMs = 5000);
void ledUpdate(uint32_t nowMs);
LedOutputState ledOutputSnapshot();
