#pragma once
// Device pairing runtime: NVS records (namespace vynl_pair), derived keys in
// RAM, the single pairing session, and HTTP bearer authorization (§2.3-2.5).
// Session functions run in the Arduino loop task only (HTTP + OLED); the
// sender task reads credentials via pairingCredentials() under a portMUX.
#include "hello_v2.h"
#include "pairing_protocol.h"

bool pairingBegin();                 // Load/create device_id and records.
uint8_t pairingCount();              // Valid records (0 = open mode).
const uint8_t *pairingDeviceId();    // 16 bytes.
uint32_t pairingGeneration();        // Increments on every pair/forget.
size_t pairingCredentials(Credential out[MAX_PAIRED_RECEIVERS]);

// HTTP: open mode -> true with slot -1. Paired -> true only for a valid bearer.
bool pairingAuthorize(const char *authorizationHeader, int *slot);

uint8_t pairingForgetAll();          // Returns records removed.
uint8_t pairingForgetSlot(int slot); // Returns remaining records.

// Pairing window (loop task).
PairError pairingOpenWindow(uint32_t nowMs);
void pairingUserCancel(uint32_t nowMs);
bool pairingButton(uint32_t nowMs);  // Knob press: true if it completed a pairing.
void pairingTick(uint32_t nowMs);
PairingSession &pairingSession();
bool pairingWindowOpen();            // Safe from any task.
