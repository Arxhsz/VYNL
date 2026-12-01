#pragma once
// Pairing math and the device pairing-session state machine (contract §2.3).
// Pure: depends only on crypto.h / dh.h hooks, so host tests replay §9.1.
#include "crypto.h"
#include "dh.h"

#include <stddef.h>
#include <stdint.h>
#include <string.h>

constexpr size_t PAIR_ID_BYTES = 16;        // device_id, receiver_id
constexpr size_t PAIR_KEY_BYTES = 32;       // K
constexpr size_t PAIR_NONCE_BYTES = 16;     // Nr, Nd
constexpr size_t PAIRING_ID_BYTES = 8;      // pairing_id
constexpr size_t PAIR_NAME_BYTES = 32;      // receiver name in NVS
constexpr size_t PAIR_RECORD_BYTES = 81;    // id16 || K32 || name32 || flags1
constexpr size_t MAX_PAIRED_RECEIVERS = 4;
constexpr uint32_t PAIR_WINDOW_MS = 120000;
constexpr uint32_t PAIR_TERMINAL_HOLD_MS = 5000;
// The code (and receiver name) must have been on the OLED this long before a
// knob press can confirm, so the user has time to check who is pairing.
constexpr uint32_t PAIR_SAS_MIN_VISIBLE_MS = 3000;

// ---- Derivations (exact byte strings from §2.3) -----------------------------
inline void pairCommit(const uint8_t *nd, const uint8_t *yd, const uint8_t *yr, uint8_t out[32]) {
    const ByteSpan parts[] = {label("VYNL-pair-commit-v1"), span(yd, DH_BYTES), span(yr, DH_BYTES)};
    hmacSha256(nd, PAIR_NONCE_BYTES, parts, 3, out);
}

inline void pairTranscript(const uint8_t *deviceId, const uint8_t *receiverId, const uint8_t *yr,
                           const uint8_t *yd, const uint8_t *nr, const uint8_t *nd,
                           uint8_t out[32]) {
    const ByteSpan parts[] = {label("VYNL-pair-v1"),          span(deviceId, PAIR_ID_BYTES),
                              span(receiverId, PAIR_ID_BYTES), span(yr, DH_BYTES),
                              span(yd, DH_BYTES),              span(nr, PAIR_NONCE_BYTES),
                              span(nd, PAIR_NONCE_BYTES)};
    sha256(parts, 7, out);
}

inline uint32_t pairSas(const uint8_t *th) {
    uint8_t digest[32];
    const ByteSpan parts[] = {label("VYNL-pair-sas-v1"), span(th, 32)};
    sha256(parts, 2, digest);
    const uint32_t v = (uint32_t(digest[0]) << 24) | (uint32_t(digest[1]) << 16) |
                       (uint32_t(digest[2]) << 8) | digest[3];
    return v % 1000000u;
}

inline void pairKey(const uint8_t *z, const uint8_t *nr, const uint8_t *nd, const uint8_t *th,
                    uint8_t out[32]) {
    uint8_t salt[PAIR_NONCE_BYTES * 2];
    memcpy(salt, nr, PAIR_NONCE_BYTES);
    memcpy(salt + PAIR_NONCE_BYTES, nd, PAIR_NONCE_BYTES);
    const ByteSpan info[] = {label("VYNL-pair-key-v1"), span(th, 32)};
    hkdfSha256_32(z, DH_BYTES, salt, sizeof(salt), info, 2, out);
}

inline void pairConfirm(const uint8_t *k, const uint8_t *th, bool device, uint8_t out[32]) {
    const ByteSpan parts[] = {device ? label("VYNL-pair-confirm-device-v1")
                                     : label("VYNL-pair-confirm-receiver-v1"),
                              span(th, 32)};
    hmacSha256(k, PAIR_KEY_BYTES, parts, 2, out);
}

struct DerivedKeys {
    uint8_t udp[32];
    uint8_t audio[32];
    uint8_t bearer[32]; // Raw; the HTTP token is its 64-char lowercase hex.
    uint8_t fingerprint[8];
};

inline void deriveKeys(const uint8_t *k, DerivedKeys &out) {
    const ByteSpan udp[] = {label("VYNL-udp-v1")};
    const ByteSpan audio[] = {label("VYNL-audio-v1")};
    const ByteSpan bearer[] = {label("VYNL-http-bearer-v1")};
    hmacSha256(k, PAIR_KEY_BYTES, udp, 1, out.udp);
    hmacSha256(k, PAIR_KEY_BYTES, audio, 1, out.audio);
    hmacSha256(k, PAIR_KEY_BYTES, bearer, 1, out.bearer);
    uint8_t digest[32];
    const ByteSpan key[] = {span(k, PAIR_KEY_BYTES)};
    sha256(key, 1, digest);
    memcpy(out.fingerprint, digest, sizeof(out.fingerprint));
}

// ---- NVS record -----------------------------------------------------------
struct PairRecord {
    bool valid = false;
    uint8_t receiverId[PAIR_ID_BYTES] = {};
    uint8_t key[PAIR_KEY_BYTES] = {};
    char name[PAIR_NAME_BYTES + 1] = {};
};

// Printable ASCII only (0x20..0x7E, else '?'), truncated to capacity-1.
inline void sanitizePrintable(const char *in, char *out, size_t capacity) {
    size_t n = 0;
    for (const unsigned char *p = reinterpret_cast<const unsigned char *>(in ? in : "");
         *p && n + 1 < capacity; ++p)
        out[n++] = (*p >= 0x20 && *p <= 0x7E) ? char(*p) : '?';
    out[n] = '\0';
}

inline void encodeRecord(const PairRecord &r, uint8_t out[PAIR_RECORD_BYTES]) {
    memset(out, 0, PAIR_RECORD_BYTES);
    memcpy(out, r.receiverId, PAIR_ID_BYTES);
    memcpy(out + 16, r.key, PAIR_KEY_BYTES);
    memcpy(out + 48, r.name, strnlen(r.name, PAIR_NAME_BYTES));
    out[80] = r.valid ? 1 : 0;
}

inline bool decodeRecord(const uint8_t *in, size_t length, PairRecord &r) {
    r = PairRecord();
    if (length != PAIR_RECORD_BYTES || !(in[80] & 1))
        return false;
    memcpy(r.receiverId, in, PAIR_ID_BYTES);
    memcpy(r.key, in + 16, PAIR_KEY_BYTES);
    char raw[PAIR_NAME_BYTES + 1] = {};
    memcpy(raw, in + 48, PAIR_NAME_BYTES);
    sanitizePrintable(raw, r.name, sizeof(r.name));
    r.valid = !allZero(r.receiverId, PAIR_ID_BYTES);
    return r.valid;
}

// "Authorization: Bearer <64 hex>" -> 32 raw bytes. Scheme is case-insensitive.
inline bool parseBearer(const char *header, uint8_t out[32]) {
    if (!header)
        return false;
    while (*header == ' ')
        ++header;
    static const char scheme[] = "bearer";
    for (size_t i = 0; i < 6; ++i) {
        char c = header[i];
        if (c >= 'A' && c <= 'Z')
            c = char(c - 'A' + 'a');
        if (c != scheme[i])
            return false;
    }
    header += 6;
    if (*header != ' ')
        return false;
    while (*header == ' ')
        ++header;
    char token[65];
    size_t n = 0;
    while (header[n] && header[n] != ' ' && n < 64) {
        token[n] = header[n];
        ++n;
    }
    token[n] = '\0';
    for (const char *rest = header + n; *rest; ++rest)
        if (*rest != ' ')
            return false;
    return n == 64 && fromHex(token, out, 32);
}

// Checks a presented bearer against every valid record without an early
// exit, so timing reveals neither the match position nor the prefix length.
// Returns the matching slot or -1.
inline int matchBearer(const uint8_t presented[32], const uint8_t (*bearers)[32],
                       const bool *valid, size_t count) {
    int slot = -1;
    for (size_t i = 0; i < count; ++i) {
        const bool equal = constantTimeEqual(presented, bearers[i], 32);
        if (valid[i] && equal && slot < 0)
            slot = int(i);
    }
    return slot;
}

// ---- Device pairing session (§2.3 state table) ------------------------------
enum class PairState : uint8_t {
    Closed,
    Open,
    Committed,
    SasShown,
    AwaitingButton,
    Paired,
    Failed,
    Cancelled,
    Expired,
};

inline const char *pairStateName(PairState s) {
    switch (s) {
    case PairState::Closed: return "closed";
    case PairState::Open: return "open";
    case PairState::Committed: return "committed";
    case PairState::SasShown: return "sas_shown";
    case PairState::AwaitingButton: return "awaiting_button";
    case PairState::Paired: return "paired";
    case PairState::Failed: return "failed";
    case PairState::Cancelled: return "cancelled";
    case PairState::Expired: return "expired";
    }
    return "closed";
}

inline bool pairStateTerminal(PairState s) {
    return s == PairState::Paired || s == PairState::Failed || s == PairState::Cancelled ||
           s == PairState::Expired;
}

enum class PairError : uint8_t {
    None,
    WindowClosed,   // 409 pairing_window_closed
    Busy,           // 409 pairing_busy
    Full,           // 409 pairing_full
    BadRequest,     // 400 bad_request (range check, malformed)
    UnknownPairing, // 404 unknown_pairing
    BadState,       // 409 bad_state
    ConfirmFailed,  // 403 confirm_failed
    Internal,       // 500 (DH failure)
};

class PairingSession {
public:
    PairState state() const { return state_; }
    bool windowOpen() const { return state_ != PairState::Closed && !pairStateTerminal(state_); }
    uint32_t sas() const { return sas_; }
    int slot() const { return slot_; }
    uint32_t remainingSeconds(uint32_t nowMs) const {
        if (!windowOpen())
            return 0;
        const uint32_t elapsed = nowMs - openedMs_;
        return elapsed >= PAIR_WINDOW_MS ? 0 : (PAIR_WINDOW_MS - elapsed + 999) / 1000;
    }
    const uint8_t *pairingId() const { return pairingId_; }
    // Sanitized receiver_name from /begin (printable ASCII; may be empty).
    const char *receiverName() const { return name_; }
    // True once confirm_r arrived and the SAS has been visible long enough.
    bool buttonReady(uint32_t nowMs) const {
        return state_ == PairState::AwaitingButton && nowMs - sasMs_ >= PAIR_SAS_MIN_VISIBLE_MS;
    }

    // Opens the 120 s window. Precomputes x_d and Y_d (one modexp).
    PairError open(uint32_t nowMs, const uint8_t *deviceId, bool storeFull) {
        if (windowOpen())
            return PairError::Busy;
        if (storeFull)
            return PairError::Full;
        wipe();
        memcpy(deviceId_, deviceId, PAIR_ID_BYTES);
        secureRandom(xd_, sizeof(xd_));
        secureRandom(pairingId_, sizeof(pairingId_));
        if (!dhPublic(xd_, yd_)) {
            wipe();
            return PairError::Internal;
        }
        state_ = PairState::Open;
        openedMs_ = nowMs;
        hasSession_ = true;
        return PairError::None;
    }

    PairError begin(uint32_t nowMs, const uint8_t *receiverId, const char *name, const uint8_t *yr,
                    uint8_t pairingIdOut[PAIRING_ID_BYTES], uint8_t ydOut[DH_BYTES],
                    uint8_t commitOut[32]) {
        tick(nowMs);
        if (state_ != PairState::Open)
            return windowOpen() ? PairError::Busy : PairError::WindowClosed;
        if (allZero(receiverId, PAIR_ID_BYTES) || !dhPublicValid(yr))
            return PairError::BadRequest;
        memcpy(receiverId_, receiverId, PAIR_ID_BYTES);
        sanitizePrintable(name, name_, sizeof(name_));
        memcpy(yr_, yr, DH_BYTES);
        secureRandom(nd_, sizeof(nd_));
        if (!dhModExp(yr_, xd_, sizeof(xd_), z_))
            return fail(nowMs, PairError::Internal);
        secureZero(xd_, sizeof(xd_)); // No longer needed once Z exists.
        pairCommit(nd_, yd_, yr_, commit_);
        memcpy(pairingIdOut, pairingId_, PAIRING_ID_BYTES);
        memcpy(ydOut, yd_, DH_BYTES);
        memcpy(commitOut, commit_, 32);
        state_ = PairState::Committed;
        return PairError::None;
    }

    PairError nonce(uint32_t nowMs, const uint8_t *pairingId, const uint8_t *nr,
                    uint8_t ndOut[PAIR_NONCE_BYTES]) {
        tick(nowMs);
        const PairError e = check(pairingId, PairState::Committed);
        if (e != PairError::None)
            return e;
        memcpy(nr_, nr, PAIR_NONCE_BYTES);
        pairTranscript(deviceId_, receiverId_, yr_, yd_, nr_, nd_, th_);
        sas_ = pairSas(th_);
        pairKey(z_, nr_, nd_, th_, key_);
        secureZero(z_, sizeof(z_));
        memcpy(ndOut, nd_, PAIR_NONCE_BYTES);
        state_ = PairState::SasShown;
        sasMs_ = nowMs;
        return PairError::None;
    }

    PairError confirm(uint32_t nowMs, const uint8_t *pairingId, const uint8_t *mac) {
        tick(nowMs);
        const PairError e = check(pairingId, PairState::SasShown);
        if (e != PairError::None)
            return e;
        uint8_t expected[32];
        pairConfirm(key_, th_, false, expected);
        const bool ok = constantTimeEqual(expected, mac, 32);
        secureZero(expected, sizeof(expected));
        if (!ok)
            return fail(nowMs, PairError::ConfirmFailed);
        pairConfirm(key_, th_, true, confirmD_);
        state_ = PairState::AwaitingButton;
        return PairError::None;
    }

    // Knob press. Only accepted after a valid confirm_r; returns the record to
    // persist. The caller stores it and then calls completed(slot).
    bool button(uint32_t nowMs, PairRecord &record) {
        tick(nowMs);
        if (!buttonReady(nowMs))
            return false;
        record = PairRecord();
        record.valid = true;
        memcpy(record.receiverId, receiverId_, PAIR_ID_BYTES);
        memcpy(record.key, key_, PAIR_KEY_BYTES);
        memcpy(record.name, name_, sizeof(record.name));
        return true;
    }
    void completed(uint32_t nowMs, int slot) {
        slot_ = slot;
        terminate(nowMs, slot >= 0 ? PairState::Paired : PairState::Failed);
    }

    PairError cancel(uint32_t nowMs, const uint8_t *pairingId) {
        tick(nowMs);
        if (!hasSession_ || !constantTimeEqual(pairingId, pairingId_, PAIRING_ID_BYTES))
            return PairError::UnknownPairing;
        if (windowOpen())
            terminate(nowMs, PairState::Cancelled);
        return PairError::None;
    }
    void userCancel(uint32_t nowMs) {
        if (windowOpen())
            terminate(nowMs, PairState::Cancelled);
    }

    // Window timeout and the 5 s terminal hold before the screen closes.
    void tick(uint32_t nowMs) {
        if (windowOpen() && nowMs - openedMs_ >= PAIR_WINDOW_MS)
            terminate(nowMs, PairState::Expired);
        if (pairStateTerminal(state_) && nowMs - terminalMs_ >= PAIR_TERMINAL_HOLD_MS)
            state_ = PairState::Closed;
    }

    // Status by pairing_id; remains answerable after closing until the next open().
    PairError status(const uint8_t *pairingId, PairState &state, uint8_t confirmOut[32],
                     bool &hasConfirm) const {
        if (!hasSession_ || !constantTimeEqual(pairingId, pairingId_, PAIRING_ID_BYTES))
            return PairError::UnknownPairing;
        state = state_ == PairState::Closed ? terminalState_ : state_;
        hasConfirm = state == PairState::Paired;
        if (hasConfirm)
            memcpy(confirmOut, confirmD_, 32);
        return PairError::None;
    }

    // Visible outcome while the terminal hold lasts (for the OLED).
    PairState lastOutcome() const { return terminalState_; }

private:
    PairError check(const uint8_t *pairingId, PairState expected) const {
        if (!hasSession_ || !constantTimeEqual(pairingId, pairingId_, PAIRING_ID_BYTES))
            return PairError::UnknownPairing;
        if (!windowOpen())
            return PairError::WindowClosed;
        if (state_ != expected)
            return PairError::BadState;
        return PairError::None;
    }
    PairError fail(uint32_t nowMs, PairError e) {
        terminate(nowMs, PairState::Failed);
        return e;
    }
    void terminate(uint32_t nowMs, PairState s) {
        state_ = s;
        terminalState_ = s;
        terminalMs_ = nowMs;
        // Keep only what status needs (pairing_id, confirm_d when paired).
        secureZero(xd_, sizeof(xd_));
        secureZero(z_, sizeof(z_));
        secureZero(key_, sizeof(key_));
        secureZero(th_, sizeof(th_));
        if (s != PairState::Paired)
            secureZero(confirmD_, sizeof(confirmD_));
        sas_ = 0;
    }
    void wipe() {
        secureZero(this, sizeof(*this));
        state_ = PairState::Closed;
        terminalState_ = PairState::Closed;
        slot_ = -1;
    }

    PairState state_ = PairState::Closed;
    PairState terminalState_ = PairState::Closed;
    bool hasSession_ = false;
    int slot_ = -1;
    uint32_t openedMs_ = 0, terminalMs_ = 0, sasMs_ = 0;
    uint32_t sas_ = 0;
    uint8_t deviceId_[PAIR_ID_BYTES] = {};
    uint8_t receiverId_[PAIR_ID_BYTES] = {};
    char name_[PAIR_NAME_BYTES + 1] = {};
    uint8_t pairingId_[PAIRING_ID_BYTES] = {};
    uint8_t xd_[DH_PRIVATE_BYTES] = {};
    uint8_t yd_[DH_BYTES] = {};
    uint8_t yr_[DH_BYTES] = {};
    uint8_t z_[DH_BYTES] = {};
    uint8_t nd_[PAIR_NONCE_BYTES] = {};
    uint8_t nr_[PAIR_NONCE_BYTES] = {};
    uint8_t th_[32] = {};
    uint8_t key_[PAIR_KEY_BYTES] = {};
    uint8_t commit_[32] = {};
    uint8_t confirmD_[32] = {};
};
