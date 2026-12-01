#include "led_controller.h"
#include "config.h"
#include "timing.h"

#include <Arduino.h>
#include <driver/gpio.h>

namespace {
LedState baseState = LedState::PoweringOn;
Deadline receiverNotice;
Deadline errorNotice;
Deadline streamStartedNotice;
Deadline streamStoppedNotice;
Deadline purpleTest;
uint32_t selfTestStarted = 0;
bool selfTest = false;
bool initialized = false;
bool lastRed = false;
bool lastBlue = false;
uint8_t audioLevel = 0;

void writeColor(bool red, bool blue) {
    if (red == lastRed && blue == lastBlue)
        return;
    // Keep the LED electrically quiet. Its PWM edge energy was coupling into
    // the PCM1808 analog path and audibly corrupting recorded audio.
    gpio_set_level(STATUS_LED_RED_PIN, red);
    gpio_set_level(STATUS_LED_BLUE_PIN, blue);
    lastRed = red;
    lastBlue = blue;
}
} // namespace

// Contract §1.3 LedState column. stream_paused deliberately reuses the
// ReceiverReady pattern; transport errors never override the state.
LedState ledStateFor(FirmwareState state) {
    switch (state) {
    case FirmwareState::Error: return LedState::CriticalError;
    case FirmwareState::WifiSetup: return LedState::SetupPortal;
    case FirmwareState::WifiConnecting: return LedState::WifiConnecting;
    case FirmwareState::WifiLost: return LedState::WifiDisconnected;
    case FirmwareState::Streaming: return LedState::Streaming;
    case FirmwareState::StreamPaused: return LedState::ReceiverReady;
    case FirmwareState::ReceiverReady: return LedState::ReceiverReady;
    case FirmwareState::Idle: return LedState::WifiConnected;
    }
    return LedState::Off;
}

bool ledBegin() {
    gpio_config_t config = {};
    config.pin_bit_mask = (1ULL << STATUS_LED_RED_PIN) | (1ULL << STATUS_LED_BLUE_PIN);
    config.mode = GPIO_MODE_INPUT_OUTPUT; // Output with electrical readback.
    config.pull_up_en = GPIO_PULLUP_DISABLE;
    config.pull_down_en = GPIO_PULLDOWN_DISABLE;
    config.intr_type = GPIO_INTR_DISABLE;
    if (gpio_config(&config) != ESP_OK)
        return false;
    initialized = true;
    // Force the first output write.
    lastRed = lastBlue = true;
    writeColor(true, false);
    return true;
}

void ledSetState(LedState state) { baseState = state; }

void ledSetAudioLevel(uint8_t level) { audioLevel = level; }

void ledNotifyReceiverFound() { receiverNotice.arm(millis(), 600); }

void ledNotifyStreamStarted() { streamStartedNotice.arm(millis(), 700); }

void ledNotifyStreamStopped() { streamStoppedNotice.arm(millis(), 350); }

void ledNotifyError() { errorNotice.arm(millis(), 1100); }

void ledStartSelfTest() {
    if (!initialized) {
        Serial.println("LED TEST: UNAVAILABLE");
        return;
    }
    selfTest = true;
    selfTestStarted = millis();
    Serial.println("LED TEST: RED");
}

void ledShowPurple(uint32_t durationMs) {
    // Diagnostic uses steady GPIO levels only: GPIO6 red HIGH, GPIO7 blue HIGH.
    // PWM remains prohibited because its edge current can couple into the ADC.
    purpleTest.arm(millis(), durationMs);
    Serial.println("LED TEST: STATIC PURPLE");
}

void ledUpdate(uint32_t now) {
    if (!initialized)
        return;
    if (selfTest) {
        const uint32_t elapsed = now - selfTestStarted;
        const uint32_t phase = elapsed / 500;
        static uint32_t reportedPhase = 0;
        if (phase >= 6) {
            selfTest = false;
            reportedPhase = 0;
            Serial.println("LED TEST: COMPLETE");
        } else {
            if (phase != reportedPhase) {
                reportedPhase = phase;
                if (phase == 2)
                    Serial.println("LED TEST: BLUE");
                else if (phase == 4)
                    Serial.println("LED TEST: BLUE (purple requires hardware isolation)");
            }
            writeColor(phase == 0, phase == 2 || phase == 4);
            return;
        }
    }
    if (purpleTest.active(now)) {
        writeColor(true, true);
        return;
    }
    // Evaluate every notice so expired timers disarm even while a persistent
    // state below owns the LED.
    const bool errorFlash = errorNotice.active(now);
    const bool startedFlash = streamStartedNotice.active(now);
    const bool stoppedFlash = streamStoppedNotice.active(now);
    const bool receiverFlash = receiverNotice.active(now);

    switch (baseState) {
    case LedState::CriticalError: {
        const uint32_t phase = now % 1100;
        writeColor(phase < 150 || (phase >= 300 && phase < 450), false);
        return;
    }
    case LedState::WifiDisconnected: {
        const uint32_t phase = now % 1000;
        writeColor(false, phase < 150 || (phase >= 300 && phase < 450));
        return;
    }
    case LedState::WifiConnecting:
        writeColor(false, now % 1000 < 500);
        return;
    case LedState::SetupPortal:
        // Blue pulse is the safe provisioning indication (not purple).
        writeColor(false, now % 1400 < 950);
        return;
    case LedState::Streaming:
        // Streaming owns the indication completely. Both DC levels remain
        // high without PWM or notification flashes, producing the quietest
        // possible purple state for the PCM1808 analog path.
        writeColor(true, true);
        return;
    default:
        break;
    }
    if (errorFlash) {
        const uint32_t remaining = errorNotice.remaining(now);
        writeColor(remaining > 950 || (remaining <= 800 && remaining > 650), false);
        return;
    }
    if (startedFlash) {
        // A state change must not look like a persistent activity blink.
        writeColor(STATUS_LED_STREAM_PURPLE, true);
        return;
    }
    if (stoppedFlash) {
        writeColor(false, true);
        return;
    }
    if (receiverFlash) {
        const uint32_t remaining = receiverNotice.remaining(now);
        const bool on = remaining > 450 || (remaining <= 300 && remaining > 150);
        writeColor(false, on);
        return;
    }

    switch (baseState) {
    case LedState::PoweringOn:
        writeColor(true, false);
        break;
    case LedState::WifiConnected:
    case LedState::ReceiverReady:
        writeColor(false, true);
        break;
    default:
        writeColor(false, false);
        break;
    }
}

LedOutputState ledOutputSnapshot() {
    if (!initialized)
        return {};
    // The commanded state and electrical readback are deliberately separate:
    // an external LED/load fault must not masquerade as a state-machine bug.
    return {lastRed, lastBlue, gpio_get_level(STATUS_LED_RED_PIN) != 0,
            gpio_get_level(STATUS_LED_BLUE_PIN) != 0};
}
