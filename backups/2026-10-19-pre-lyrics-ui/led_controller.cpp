#include "led_controller.h"
#include "config.h"

#include <Arduino.h>
#include <driver/gpio.h>

namespace {
LedState baseState = LedState::PoweringOn;
uint32_t receiverNoticeUntil = 0;
uint32_t errorNoticeUntil = 0;
uint32_t streamStartedUntil = 0;
uint32_t streamStoppedUntil = 0;
uint32_t selfTestStarted = 0;
uint32_t purpleTestUntil = 0;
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

bool active(uint32_t now, uint32_t deadline) { return int32_t(deadline - now) > 0; }
} // namespace

bool ledBegin() {
    gpio_config_t config = {};
    config.pin_bit_mask = (1ULL << STATUS_LED_RED_PIN) | (1ULL << STATUS_LED_BLUE_PIN);
    config.mode = GPIO_MODE_OUTPUT;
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

void ledNotifyReceiverFound() { receiverNoticeUntil = millis() + 600; }

void ledNotifyStreamStarted() { streamStartedUntil = millis() + 700; }

void ledNotifyStreamStopped() { streamStoppedUntil = millis() + 350; }

void ledNotifyError() { errorNoticeUntil = millis() + 1100; }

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
    purpleTestUntil = millis() + durationMs;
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
    if (active(now, purpleTestUntil)) {
        writeColor(true, true);
        return;
    }
    if (baseState == LedState::CriticalError) {
        const uint32_t phase = now % 1100;
        writeColor(phase < 150 || (phase >= 300 && phase < 450), false);
        return;
    }
    if (baseState == LedState::WifiDisconnected) {
        const uint32_t phase = now % 1000;
        writeColor(false, phase < 150 || (phase >= 300 && phase < 450));
        return;
    }
    if (baseState == LedState::WifiConnecting) {
        writeColor(false, now % 1000 < 500);
        return;
    }
    if (baseState == LedState::SetupPortal) {
        // Blue pulse is the safe provisioning indication.
        const bool on = now % 1400 < 950;
        writeColor(false, on);
        return;
    }
    if (active(now, errorNoticeUntil)) {
        const uint32_t remaining = errorNoticeUntil - now;
        writeColor(remaining > 950 || (remaining <= 800 && remaining > 650), false);
        return;
    }
    if (active(now, streamStartedUntil)) {
        // A state change must not look like a persistent activity blink.
        writeColor(STATUS_LED_STREAM_PURPLE, true);
        return;
    }
    if (active(now, streamStoppedUntil)) {
        writeColor(false, true);
        return;
    }
    if (baseState != LedState::Streaming && active(now, receiverNoticeUntil)) {
        const uint32_t remaining = receiverNoticeUntil - now;
        const bool on = remaining > 450 || (remaining <= 300 && remaining > 150);
        writeColor(false, on);
        return;
    }

    switch (baseState) {
    case LedState::PoweringOn:
        writeColor(true, false);
        break;
    case LedState::WifiConnected:
        writeColor(false, true);
        break;
    case LedState::ReceiverReady:
        writeColor(false, true);
        break;
    case LedState::Streaming:
        // Stable purple is direct DC drive only. No LED PWM or audio-reactive
        // flashes are used, so there are no switching edges in the ADC path.
        writeColor(STATUS_LED_STREAM_PURPLE, true);
        break;
    case LedState::Off:
        writeColor(false, false);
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
