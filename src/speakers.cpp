#include "speakers.h"

#include <freertos/FreeRTOS.h>

namespace {
portMUX_TYPE mux = portMUX_INITIALIZER_UNLOCKED;
SpeakerModel model;
} // namespace

void speakersPublish(const SpeakerOutput *items, uint8_t count, const char *activeId,
                     uint32_t rev, uint32_t nowMs) {
    portENTER_CRITICAL(&mux);
    model.setList(items, count, activeId, rev, nowMs);
    portEXIT_CRITICAL(&mux);
}

uint32_t speakersSelect(const char *outputId, uint32_t nowMs) {
    portENTER_CRITICAL(&mux);
    const uint32_t id = model.select(outputId, nowMs);
    portEXIT_CRITICAL(&mux);
    return id;
}

ResultError speakersResult(uint32_t requestId, const char *status, const char *message,
                           uint32_t nowMs) {
    portENTER_CRITICAL(&mux);
    const ResultError e = model.result(requestId, status, message, nowMs);
    portEXIT_CRITICAL(&mux);
    return e;
}

void speakersTick(uint32_t nowMs) {
    portENTER_CRITICAL(&mux);
    model.tick(nowMs);
    portEXIT_CRITICAL(&mux);
}

void speakersSnapshot(SpeakerModel &out) {
    portENTER_CRITICAL(&mux);
    out = model;
    portEXIT_CRITICAL(&mux);
}

uint16_t speakersCtlSeq() {
    portENTER_CRITICAL(&mux);
    const uint16_t seq = model.ctlSeq;
    portEXIT_CRITICAL(&mux);
    return seq;
}
