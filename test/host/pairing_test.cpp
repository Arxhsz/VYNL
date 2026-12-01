// Pairing session state machine (§2.3) replaying the §9.1 vectors, error
// paths, window timeout, NVS record encoding and bearer handling.
#include "contract_vectors.h"
#include "host_platform.h"
#include "pairing_protocol.h"

#include <cassert>
#include <cstring>

namespace {
using contract_vectors::fill;
using contract_vectors::hexIs;

uint8_t deviceId[16], receiverId[16], nr[16], nd[16], xr[32], xd[32], yr[256];
const uint8_t pid[8] = {1, 2, 3, 4, 5, 6, 7, 8};

void setup() {
    fill(deviceId, 0x10, 16);
    fill(receiverId, 0xA0, 16);
    fill(nr, 0x20, 16);
    fill(nd, 0x30, 16);
    contract_vectors::h256("vynl test receiver private", xr);
    contract_vectors::h256("vynl test device private", xd);
    assert(dhPublic(xr, yr));
}

// open() draws x_d then pairing_id; begin() draws Nd.
void openWithVectors(PairingSession &s, uint32_t now) {
    host_platform::queue(xd, 32);
    host_platform::queue(pid, 8);
    assert(s.open(now, deviceId, false) == PairError::None);
    host_platform::queue(nd, 16);
}

void fullFlow() {
    PairingSession s;
    openWithVectors(s, 1000);
    assert(s.windowOpen() && s.state() == PairState::Open && s.remainingSeconds(1000) == 120);
    uint8_t outId[8], yd[256], commit[32];
    assert(s.begin(2000, receiverId, "Studio\xE2\x80\x99s Mac", yr, outId, yd, commit) ==
           PairError::None);
    assert(memcmp(outId, pid, 8) == 0 && hexIs(yd, 256, contract_vectors::YD));
    assert(hexIs(commit, 32, "0802c295f7c6abe6e1e9f8954786a04de31bb2fdc13752a035d001facea785b9"));
    // Second /begin while committed: busy.
    assert(s.begin(2100, receiverId, "", yr, outId, yd, commit) == PairError::Busy);
    // Button before confirmation is ignored.
    PairRecord rec;
    assert(!s.button(2200, rec));
    uint8_t ndOut[16];
    uint8_t wrong[8] = {9};
    assert(s.nonce(2300, wrong, nr, ndOut) == PairError::UnknownPairing);
    assert(s.nonce(2300, pid, nr, ndOut) == PairError::None && memcmp(ndOut, nd, 16) == 0);
    assert(s.state() == PairState::SasShown && s.sas() == 587673);
    assert(!s.button(2400, rec)); // Knob ignored in sas_shown.
    uint8_t confirmR[32];
    assert(fromHex("6947c9780d7f214efb6d75a59ad9d4cc05a4595812d9bccc7aee05a5c0b04300", confirmR, 32));
    assert(s.confirm(2500, pid, confirmR) == PairError::None);
    assert(s.state() == PairState::AwaitingButton);
    PairState st;
    uint8_t confirmD[32];
    bool has = true;
    assert(s.status(pid, st, confirmD, has) == PairError::None && st == PairState::AwaitingButton && !has);
    // The SAS (shown at 2300) must have been visible for PAIR_SAS_MIN_VISIBLE_MS.
    assert(!s.buttonReady(2600) && !s.button(2600, rec));
    assert(!s.button(2300 + PAIR_SAS_MIN_VISIBLE_MS - 1, rec));
    assert(s.state() == PairState::AwaitingButton && strcmp(s.receiverName(), "Studio???s Mac") == 0);
    assert(s.buttonReady(2300 + PAIR_SAS_MIN_VISIBLE_MS));
    assert(s.button(2300 + PAIR_SAS_MIN_VISIBLE_MS, rec) && rec.valid && memcmp(rec.receiverId, receiverId, 16) == 0);
    assert(hexIs(rec.key, 32, "9d981a2ea6d23bfa7e4da2292d2560cd0d71068b34f5c6c22eea858dca38bde5"));
    assert(strcmp(rec.name, "Studio???s Mac") == 0); // Device stores printable ASCII only.
    s.completed(2600, 1);
    assert(s.state() == PairState::Paired && !s.windowOpen());
    assert(s.status(pid, st, confirmD, has) == PairError::None && st == PairState::Paired && has);
    assert(hexIs(confirmD, 32, "c8e745cfc912d9ab9718949dd9ad2e97050fe99c733b7e0effaf1c4d4f1d9210"));
    assert(s.slot() == 1);
    // Closes after the 5 s hold but stays queryable until the next window.
    s.tick(2600 + PAIR_TERMINAL_HOLD_MS);
    assert(s.state() == PairState::Closed);
    assert(s.status(pid, st, confirmD, has) == PairError::None && st == PairState::Paired);
    // /begin after close: window closed.
    assert(s.begin(9000, receiverId, "", yr, outId, yd, commit) == PairError::WindowClosed);
}

void failurePaths() {
    uint8_t outId[8], yd[256], commit[32], ndOut[16];
    // Bad confirmation fails and closes the window.
    PairingSession s;
    openWithVectors(s, 0);
    assert(s.begin(10, receiverId, "x", yr, outId, yd, commit) == PairError::None);
    assert(s.nonce(20, pid, nr, ndOut) == PairError::None);
    uint8_t bad[32] = {};
    assert(s.confirm(30, pid, bad) == PairError::ConfirmFailed && s.state() == PairState::Failed);
    PairRecord rec;
    assert(!s.button(40, rec));
    // Out-of-order messages.
    PairingSession o;
    openWithVectors(o, 0);
    assert(o.nonce(10, pid, nr, ndOut) == PairError::BadState);
    assert(o.confirm(10, pid, bad) == PairError::BadState);
    // Public value range check (Y <= 1, Y >= p-1).
    uint8_t y[256] = {};
    y[255] = 1;
    assert(o.begin(10, receiverId, "", y, outId, yd, commit) == PairError::BadRequest);
    memcpy(y, DH_GROUP14_P, 256);
    y[255] -= 1; // p - 1
    assert(!dhPublicValid(y) && o.begin(10, receiverId, "", y, outId, yd, commit) == PairError::BadRequest);
    y[255] -= 1; // p - 2 is valid
    assert(dhPublicValid(y));
    uint8_t zeroId[16] = {};
    assert(o.begin(10, zeroId, "", yr, outId, yd, commit) == PairError::BadRequest);
    // Cancel from the Mac, then from the knob.
    assert(o.cancel(20, pid) == PairError::None && o.state() == PairState::Cancelled);
    PairingSession k;
    openWithVectors(k, 0);
    k.userCancel(5);
    assert(k.state() == PairState::Cancelled && k.lastOutcome() == PairState::Cancelled);
    // Window timeout after 120 s, even when awaiting the button.
    PairingSession t;
    openWithVectors(t, 1000);
    t.tick(1000 + PAIR_WINDOW_MS - 1);
    assert(t.windowOpen());
    t.tick(1000 + PAIR_WINDOW_MS);
    assert(t.state() == PairState::Expired);
    assert(t.begin(1000 + PAIR_WINDOW_MS, receiverId, "", yr, outId, yd, commit) ==
           PairError::WindowClosed);
    // Full store refuses to open; an open window refuses a second open.
    PairingSession f;
    assert(f.open(0, deviceId, true) == PairError::Full && !f.windowOpen());
    openWithVectors(f, 0);
    assert(f.open(1, deviceId, false) == PairError::Busy);
    host_platform::queued().clear();
}

void recordsAndBearer() {
    PairRecord r;
    r.valid = true;
    fill(r.receiverId, 0xA0, 16);
    fill(r.key, 0, 32);
    strcpy(r.name, "Studio's MacBook Pro");
    uint8_t blob[PAIR_RECORD_BYTES];
    encodeRecord(r, blob);
    assert(blob[80] == 1 && memcmp(blob + 16, r.key, 32) == 0 && blob[48 + 20] == 0);
    PairRecord back;
    assert(decodeRecord(blob, sizeof(blob), back) && strcmp(back.name, r.name) == 0);
    assert(memcmp(back.key, r.key, 32) == 0);
    blob[80] = 0;
    assert(!decodeRecord(blob, sizeof(blob), back));
    assert(!decodeRecord(blob, 80, back));

    // §9.2 bearer for K = 00..1f.
    const char *token = "a028461cb030266e037f517db6cd458ebbce6db109bc855212a879f3b10e111f";
    DerivedKeys d;
    deriveKeys(r.key, d);
    char header[80];
    snprintf(header, sizeof(header), "Bearer %s", token);
    uint8_t presented[32];
    assert(parseBearer(header, presented) && memcmp(presented, d.bearer, 32) == 0);
    snprintf(header, sizeof(header), "bearer   %s  ", "A028461CB030266E037F517DB6CD458EBBCE6DB109BC855212A879F3B10E111F");
    assert(parseBearer(header, presented) && memcmp(presented, d.bearer, 32) == 0);
    assert(!parseBearer("", presented) && !parseBearer(nullptr, presented));
    assert(!parseBearer("Basic abc", presented));
    snprintf(header, sizeof(header), "Bearer %.63s", token);
    assert(!parseBearer(header, presented)); // Short.
    snprintf(header, sizeof(header), "Bearer %s0", token);
    assert(!parseBearer(header, presented)); // Long.
    snprintf(header, sizeof(header), "Bearer %s x", token);
    assert(!parseBearer(header, presented)); // Trailing junk.
    snprintf(header, sizeof(header), "Bearer%s", token);
    assert(!parseBearer(header, presented)); // No separator.

    uint8_t bearers[4][32] = {};
    bool valid[4] = {true, false, true, false};
    memcpy(bearers[2], d.bearer, 32);
    memcpy(bearers[1], d.bearer, 32); // Same token in an invalid slot never matches.
    assert(matchBearer(d.bearer, bearers, valid, 4) == 2);
    uint8_t other[32];
    memcpy(other, d.bearer, 32);
    other[31] ^= 1;
    assert(matchBearer(other, bearers, valid, 4) == -1);
    assert(constantTimeEqual(d.bearer, bearers[2], 32) && !constantTimeEqual(other, bearers[2], 32));
}
} // namespace

int main() {
    setup();
    fullFlow();
    failurePaths();
    recordsAndBearer();
}
