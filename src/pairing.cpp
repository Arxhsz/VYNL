#include "pairing.h"

#include <Arduino.h>
#include <Preferences.h>

namespace {
constexpr const char *NAMESPACE = "vynl_pair";
portMUX_TYPE mux = portMUX_INITIALIZER_UNLOCKED;
PairRecord records[MAX_PAIRED_RECEIVERS];
DerivedKeys keys[MAX_PAIRED_RECEIVERS];
uint8_t deviceId[PAIR_ID_BYTES] = {};
volatile uint32_t generation = 1;
volatile bool windowOpenFlag = false;
PairingSession session;
Preferences prefs;
bool prefsOk = false;

const char *recordKey(size_t i) {
    static const char *names[MAX_PAIRED_RECEIVERS] = {"r0", "r1", "r2", "r3"};
    return names[i];
}

uint8_t countLocked() {
    uint8_t n = 0;
    for (const PairRecord &r : records)
        n += r.valid;
    return n;
}

void fingerprintHex(const DerivedKeys &k, char out[17]) { toHex(k.fingerprint, 8, out); }

// Persists one slot and the count. Never called per HELLO (pair/forget only).
void persist(size_t slot) {
    if (!prefsOk)
        return;
    if (records[slot].valid) {
        uint8_t blob[PAIR_RECORD_BYTES];
        encodeRecord(records[slot], blob);
        prefs.putBytes(recordKey(slot), blob, sizeof(blob));
        secureZero(blob, sizeof(blob));
    } else {
        prefs.remove(recordKey(slot));
    }
    prefs.putUChar("count", countLocked());
}

void bumpGeneration() { generation = generation + 1; }
} // namespace

bool pairingBegin() {
    prefsOk = prefs.begin(NAMESPACE, false);
    if (!prefsOk) {
        Serial.println("PAIR nvs unavailable; open mode");
        secureRandom(deviceId, sizeof(deviceId));
        return false;
    }
    if (prefs.getBytesLength("dev_id") != PAIR_ID_BYTES ||
        prefs.getBytes("dev_id", deviceId, PAIR_ID_BYTES) != PAIR_ID_BYTES ||
        allZero(deviceId, PAIR_ID_BYTES)) {
        secureRandom(deviceId, sizeof(deviceId));
        prefs.putBytes("dev_id", deviceId, PAIR_ID_BYTES);
    }
    for (size_t i = 0; i < MAX_PAIRED_RECEIVERS; ++i) {
        uint8_t blob[PAIR_RECORD_BYTES];
        records[i] = PairRecord();
        if (prefs.getBytesLength(recordKey(i)) == PAIR_RECORD_BYTES &&
            prefs.getBytes(recordKey(i), blob, sizeof(blob)) == sizeof(blob) &&
            decodeRecord(blob, sizeof(blob), records[i])) {
            deriveKeys(records[i].key, keys[i]);
            char fp[17];
            fingerprintHex(keys[i], fp);
            Serial.printf("PAIR record slot=%u fp=%s\n", unsigned(i), fp);
        }
        secureZero(blob, sizeof(blob));
    }
    const uint8_t n = countLocked();
    if (prefs.getUChar("count", 0xFF) != n)
        prefs.putUChar("count", n);
    Serial.printf("PAIR mode=%s receivers=%u\n", n ? "paired" : "open", unsigned(n));
    return true;
}

uint8_t pairingCount() {
    portENTER_CRITICAL(&mux);
    const uint8_t n = countLocked();
    portEXIT_CRITICAL(&mux);
    return n;
}

const uint8_t *pairingDeviceId() { return deviceId; }

uint32_t pairingGeneration() { return generation; }

size_t pairingCredentials(Credential out[MAX_PAIRED_RECEIVERS]) {
    size_t n = 0;
    portENTER_CRITICAL(&mux);
    for (size_t i = 0; i < MAX_PAIRED_RECEIVERS; ++i) {
        out[i] = Credential();
        if (!records[i].valid)
            continue;
        out[i].valid = true;
        memcpy(out[i].receiverId, records[i].receiverId, PAIR_ID_BYTES);
        memcpy(out[i].udp, keys[i].udp, 32);
        memcpy(out[i].audio, keys[i].audio, 32);
        ++n;
    }
    portEXIT_CRITICAL(&mux);
    return n;
}

bool pairingAuthorize(const char *header, int *slot) {
    *slot = -1;
    uint8_t bearers[MAX_PAIRED_RECEIVERS][32];
    bool valid[MAX_PAIRED_RECEIVERS];
    portENTER_CRITICAL(&mux);
    const uint8_t n = countLocked();
    for (size_t i = 0; i < MAX_PAIRED_RECEIVERS; ++i) {
        valid[i] = records[i].valid;
        memcpy(bearers[i], keys[i].bearer, 32);
    }
    portEXIT_CRITICAL(&mux);
    bool ok = n == 0; // Open mode: no auth (header ignored).
    uint8_t presented[32];
    if (!ok && parseBearer(header, presented)) {
        *slot = matchBearer(presented, bearers, valid, MAX_PAIRED_RECEIVERS);
        ok = *slot >= 0;
    }
    secureZero(bearers, sizeof(bearers));
    secureZero(presented, sizeof(presented));
    return ok;
}

uint8_t pairingForgetAll() {
    uint8_t removed = 0;
    portENTER_CRITICAL(&mux);
    for (size_t i = 0; i < MAX_PAIRED_RECEIVERS; ++i) {
        removed += records[i].valid;
        secureZero(&records[i], sizeof(records[i]));
        secureZero(&keys[i], sizeof(keys[i]));
    }
    portEXIT_CRITICAL(&mux);
    for (size_t i = 0; i < MAX_PAIRED_RECEIVERS; ++i)
        persist(i);
    bumpGeneration();
    Serial.printf("PAIR forget all removed=%u\n", unsigned(removed));
    return removed;
}

uint8_t pairingForgetSlot(int slot) {
    if (slot < 0 || slot >= int(MAX_PAIRED_RECEIVERS))
        return pairingCount();
    portENTER_CRITICAL(&mux);
    secureZero(&records[slot], sizeof(records[slot]));
    secureZero(&keys[slot], sizeof(keys[slot]));
    portEXIT_CRITICAL(&mux);
    persist(size_t(slot));
    bumpGeneration();
    Serial.printf("PAIR forget slot=%d\n", slot);
    return pairingCount();
}

PairError pairingOpenWindow(uint32_t nowMs) {
    // One 2048-bit modexp (Y_d) runs here, in the priority-1 loop task. The
    // priority-3 sender and priority-5 capture tasks preempt it, and the loop
    // task is not on the task watchdog, so audio timing is unaffected.
    const PairError e = session.open(nowMs, deviceId, pairingCount() >= MAX_PAIRED_RECEIVERS);
    windowOpenFlag = session.windowOpen();
    if (e == PairError::None)
        Serial.println("PAIR window open");
    return e;
}

void pairingUserCancel(uint32_t nowMs) {
    session.userCancel(nowMs);
    windowOpenFlag = session.windowOpen();
}

bool pairingButton(uint32_t nowMs) {
    PairRecord record;
    if (!session.button(nowMs, record))
        return false;
    int slot = -1;
    // Derive outside the critical section: the SHA accelerator driver takes a
    // mutex, which must never happen with interrupts disabled.
    DerivedKeys derived;
    deriveKeys(record.key, derived);
    portENTER_CRITICAL(&mux);
    // Re-pairing a known receiver_id replaces that record; else first free slot.
    for (size_t i = 0; i < MAX_PAIRED_RECEIVERS && slot < 0; ++i)
        if (records[i].valid && constantTimeEqual(records[i].receiverId, record.receiverId, 16))
            slot = int(i);
    for (size_t i = 0; i < MAX_PAIRED_RECEIVERS && slot < 0; ++i)
        if (!records[i].valid)
            slot = int(i);
    if (slot >= 0) {
        records[slot] = record;
        keys[slot] = derived;
    }
    portEXIT_CRITICAL(&mux);
    char fp[17] = "";
    if (slot >= 0) {
        persist(size_t(slot));
        fingerprintHex(keys[slot], fp);
        bumpGeneration();
        Serial.printf("PAIR ok slot=%d fp=%s\n", slot, fp);
    } else {
        Serial.println("PAIR fail reason=full");
    }
    secureZero(&record, sizeof(record));
    secureZero(&derived, sizeof(derived));
    session.completed(nowMs, slot);
    windowOpenFlag = session.windowOpen();
    return slot >= 0;
}

void pairingTick(uint32_t nowMs) {
    const PairState before = session.state();
    session.tick(nowMs);
    const PairState after = session.state();
    if (before != after && (after == PairState::Expired))
        Serial.println("PAIR fail reason=expired");
    windowOpenFlag = session.windowOpen();
}

PairingSession &pairingSession() { return session; }

bool pairingWindowOpen() { return windowOpenFlag; }
