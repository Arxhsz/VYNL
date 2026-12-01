#include "device_state.h"

#include <freertos/FreeRTOS.h>

namespace {
portMUX_TYPE mux = portMUX_INITIALIZER_UNLOCKED;
FirmwareState currentState = FirmwareState::WifiConnecting;
DeviceHealth currentHealth;
} // namespace

void deviceStatePublish(FirmwareState state, const DeviceHealth &health) {
    portENTER_CRITICAL(&mux);
    currentState = state;
    currentHealth = health;
    portEXIT_CRITICAL(&mux);
}

FirmwareState deviceState() {
    portENTER_CRITICAL(&mux);
    const FirmwareState result = currentState;
    portEXIT_CRITICAL(&mux);
    return result;
}

DeviceHealth deviceHealth() {
    portENTER_CRITICAL(&mux);
    const DeviceHealth result = currentHealth;
    portEXIT_CRITICAL(&mux);
    return result;
}
