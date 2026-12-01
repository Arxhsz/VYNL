#pragma once
// Thread-safe wrapper around SpeakerModel (contract §4). HTTP and OLED run in
// the loop task; the sender task only reads ctl_seq for ACKs.
#include "speakers_model.h"

void speakersPublish(const SpeakerOutput *items, uint8_t count, const char *activeId,
                     uint32_t rev, uint32_t nowMs);
uint32_t speakersSelect(const char *outputId, uint32_t nowMs);
ResultError speakersResult(uint32_t requestId, const char *status, const char *message,
                           uint32_t nowMs);
void speakersTick(uint32_t nowMs);
void speakersSnapshot(SpeakerModel &out);
uint16_t speakersCtlSeq();
