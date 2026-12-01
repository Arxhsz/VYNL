#pragma once
// HELLO/ACK v1+v2 processing, challenge rotation, replay protection, reject
// rate limiting and lease rules (contract §1.3, §2.5, §3.1-3.3, §3.5).
// Pure (crypto.h hooks only): the sender task owns one HelloProcessor and the
// host tests drive the same object with the §9 vectors.
#include "crypto.h"
#include "hello.h"
#include "packet.h"

#include <stddef.h>
#include <stdint.h>
#include <string.h>

constexpr size_t HELLO_V2_SIZE = 56;
constexpr size_t ACK_V2_SIZE = 56;
constexpr size_t V2_TAG_BYTES = 16;
constexpr size_t CHALLENGE_BYTES = 8;
constexpr uint32_t HELLO_LEASE_MS = 10000;     // RECEIVER_TIMEOUT_MS
constexpr uint32_t LEASE_TAKEOVER_MS = 3000;
constexpr uint32_t CHALLENGE_ROTATE_MS = 30000;
constexpr uint32_t REJECT_REPLY_MIN_MS = 1000;
constexpr size_t REJECT_TRACKED_IPS = 8;
constexpr size_t MAX_CREDENTIALS = 4;

enum class AckStatus : uint8_t { Ok = 0, Challenge = 1, Busy = 2, Unauthorized = 3 };

constexpr uint8_t DEV_PAIRED = 1u << 0;
constexpr uint8_t DEV_AUDIO_TAG = 1u << 1;
constexpr uint8_t DEV_STREAM_REQUESTED = 1u << 2;
constexpr uint8_t DEV_STREAMING = 1u << 3;
constexpr uint8_t DEV_PAIR_WINDOW_OPEN = 1u << 4;

struct HelloV2 {
    uint8_t caps = 0;
    uint16_t port = 0;
    uint32_t token = 0;
    uint8_t receiverId[16] = {};
    uint32_t counter = 0;
    uint8_t challenge[CHALLENGE_BYTES] = {};
    uint8_t tag[V2_TAG_BYTES] = {};
};

inline void truncatedTag(const uint8_t *key, const uint8_t *body40, uint8_t out[V2_TAG_BYTES]) {
    uint8_t full[32];
    const ByteSpan part = span(body40, 40);
    hmacSha256(key, 32, &part, 1, full);
    memcpy(out, full, V2_TAG_BYTES);
}

inline bool parseHelloV2(const uint8_t *d, size_t n, HelloV2 &h) {
    h = HelloV2();
    if (n != HELLO_V2_SIZE || memcmp(d, "VYHL", 4) != 0 || d[4] != 2)
        return false;
    h.caps = d[5];
    h.port = getBE16(d + 6);
    h.token = getBE32(d + 8);
    memcpy(h.receiverId, d + 12, 16);
    h.counter = getBE32(d + 28);
    memcpy(h.challenge, d + 32, CHALLENGE_BYTES);
    memcpy(h.tag, d + 40, V2_TAG_BYTES);
    return h.port >= 1024;
}

// kUdp == nullptr writes an all-zero (untagged) tag.
inline void encodeHelloV2(const HelloV2 &h, const uint8_t *kUdp, uint8_t out[HELLO_V2_SIZE]) {
    memcpy(out, "VYHL", 4);
    out[4] = 2;
    out[5] = h.caps;
    putBE16(out + 6, h.port);
    putBE32(out + 8, h.token);
    memcpy(out + 12, h.receiverId, 16);
    putBE32(out + 28, h.counter);
    memcpy(out + 32, h.challenge, CHALLENGE_BYTES);
    if (kUdp)
        truncatedTag(kUdp, out, out + 40);
    else
        memset(out + 40, 0, V2_TAG_BYTES);
}

inline bool helloV2TagValid(const uint8_t *hello56, const uint8_t *kUdp) {
    uint8_t expected[V2_TAG_BYTES];
    truncatedTag(kUdp, hello56, expected);
    return constantTimeEqual(expected, hello56 + 40, V2_TAG_BYTES);
}

struct AckV2 {
    AckStatus status = AckStatus::Ok;
    uint16_t port = 0;
    uint32_t token = 0;
    uint8_t format = 0;
    uint8_t flags = 0;
    uint16_t ctlSeq = 0;
    uint32_t bootId = 0;
    uint32_t session = 0;
    uint32_t counter = 0;
    uint8_t challenge[CHALLENGE_BYTES] = {};
};

inline void encodeAckV2(const AckV2 &a, const uint8_t *kUdp, uint8_t out[ACK_V2_SIZE]) {
    memcpy(out, "VYOK", 4);
    out[4] = 2;
    out[5] = uint8_t(a.status);
    putBE16(out + 6, a.port);
    putBE32(out + 8, a.token);
    out[12] = a.format;
    out[13] = a.flags;
    putBE16(out + 14, a.ctlSeq);
    putBE32(out + 16, a.bootId);
    putBE32(out + 20, a.session);
    putBE32(out + 24, a.counter);
    memcpy(out + 28, a.challenge, CHALLENGE_BYTES);
    memset(out + 36, 0, 4);
    if (kUdp)
        truncatedTag(kUdp, out, out + 40);
    else
        memset(out + 40, 0, V2_TAG_BYTES);
}

// §3.5: HMAC(K_audio, header || payload || instance_token BE || boot_id BE)[0:8].
inline void audioPacketTag(const uint8_t *kAudio, const uint8_t *packet, size_t length,
                           uint32_t token, uint32_t bootId, uint8_t out[AUDIO_TAG_BYTES]) {
    uint8_t trailer[8];
    putBE32(trailer, token);
    putBE32(trailer + 4, bootId);
    const ByteSpan parts[] = {span(packet, length), span(trailer, 8)};
    uint8_t full[32];
    hmacSha256(kAudio, 32, parts, 2, full);
    memcpy(out, full, AUDIO_TAG_BYTES);
}

struct ChallengeState {
    uint8_t current[CHALLENGE_BYTES] = {};
    uint8_t previous[CHALLENGE_BYTES] = {};
    bool hasPrevious = false;
    uint32_t rotatedMs = 0;

    static void fresh(uint8_t *c) {
        do
            secureRandom(c, CHALLENGE_BYTES);
        while (allZero(c, CHALLENGE_BYTES));
    }
    void init(uint32_t nowMs) {
        fresh(current);
        memset(previous, 0, sizeof(previous));
        hasPrevious = false;
        rotatedMs = nowMs;
    }
    bool tick(uint32_t nowMs) {
        if (nowMs - rotatedMs < CHALLENGE_ROTATE_MS)
            return false;
        memcpy(previous, current, CHALLENGE_BYTES);
        hasPrevious = true;
        fresh(current);
        rotatedMs = nowMs;
        return true;
    }
    bool accepts(const uint8_t *c) const {
        if (allZero(c, CHALLENGE_BYTES))
            return false;
        const bool cur = constantTimeEqual(c, current, CHALLENGE_BYTES);
        const bool prev = hasPrevious && constantTimeEqual(c, previous, CHALLENGE_BYTES);
        return cur || prev;
    }
};

// A HELLO carrying a retired token is refused for this long after the token
// was superseded: a captured HELLO stays challenge-valid for at most two
// rotation periods (current + previous), plus margin for a late tick().
constexpr size_t RETIRED_TOKENS = 4;
constexpr uint32_t RETIRED_TOKEN_HOLD_MS = 2 * CHALLENGE_ROTATE_MS + 10000;

// Per-record replay state (RAM only): accept iff the counter grew for the
// current token, or the token is new. A token change retires the old token so a
// captured HELLO from a previous receiver instance cannot flip the lease back
// while its challenge is still accepted.
struct ReplayState {
    struct Retired {
        bool used = false;
        uint32_t token = 0;
        uint32_t retiredMs = 0;
    };
    bool valid = false;
    uint32_t instance = 0;
    uint32_t counter = 0;
    Retired retired[RETIRED_TOKENS];
    uint8_t retiredNext = 0;

    bool isRetired(uint32_t token, uint32_t nowMs) const {
        for (const Retired &e : retired)
            if (e.used && e.token == token && nowMs - e.retiredMs < RETIRED_TOKEN_HOLD_MS)
                return true;
        return false;
    }
    bool accept(uint32_t token, uint32_t ctr, uint32_t nowMs) {
        if (valid && token == instance) {
            if (ctr <= counter)
                return false;
            counter = ctr;
            return true;
        }
        if (isRetired(token, nowMs))
            return false;
        if (valid) {
            Retired &e = retired[retiredNext];
            e.used = true;
            e.token = instance;
            e.retiredMs = nowMs;
            retiredNext = uint8_t((retiredNext + 1) % RETIRED_TOKENS);
        }
        valid = true;
        instance = token;
        counter = ctr;
        return true;
    }
};

// At most one UNAUTHORIZED reply per source IP per second; 8 IPs, LRU.
struct RejectLimiter {
    struct Entry {
        bool used = false;
        uint32_t ip = 0;
        uint32_t lastMs = 0;
    } entries[REJECT_TRACKED_IPS];

    bool allow(uint32_t ip, uint32_t nowMs) {
        Entry *slot = nullptr;
        for (Entry &e : entries)
            if (e.used && e.ip == ip) {
                if (nowMs - e.lastMs < REJECT_REPLY_MIN_MS)
                    return false;
                slot = &e;
                break;
            }
        if (!slot) {
            slot = &entries[0];
            for (Entry &e : entries) {
                if (!e.used) {
                    slot = &e;
                    break;
                }
                if (nowMs - e.lastMs > nowMs - slot->lastMs)
                    slot = &e; // Least recently replied.
            }
        }
        slot->used = true;
        slot->ip = ip;
        slot->lastMs = nowMs;
        return true;
    }
};

struct Credential {
    bool valid = false;
    uint8_t receiverId[16] = {};
    uint8_t udp[32] = {};
    uint8_t audio[32] = {};
};

struct Lease {
    bool active = false;
    uint32_t ip = 0;      // Network byte order as stored in sockaddr_in.
    uint16_t port = 0;    // Host order.
    uint32_t token = 0;
    uint8_t version = 0;  // HELLO version: audio packets use the same.
    uint8_t caps = 0;
    int8_t slot = -1;     // Credential slot, -1 = open lease.
    bool authenticated = false;
    WireFormat format = WireFormat::S16LE;
    bool audioTag = false;
    uint32_t lastHelloMs = 0;
    uint8_t receiverId[16] = {};
};

// Device facts the ACK reports; sampled by the sender for each HELLO.
struct DeviceContext {
    bool streamRequested = false;
    bool streaming = false; // Currently sending to the lease holder.
    bool pairWindowOpen = false;
    bool allowS24 = true;
    bool allowAudioTag = true;
    uint16_t ctlSeq = 0;
    uint32_t bootId = 0;
    uint32_t session = 0;
};

struct HelloStats {
    uint32_t hellos = 0, helloInvalid = 0, helloRejected = 0, helloRejectedV1 = 0;
    uint32_t helloReplays = 0, challengesSent = 0, busy = 0, rejectRepliesSuppressed = 0;
    uint32_t maxHelloGapMs = 0;
};

struct HelloResponse {
    size_t length = 0;          // 0 = no reply.
    uint8_t data[ACK_V2_SIZE] = {};
    bool newSession = false;    // Lease holder/version/caps changed.
    bool rejected = false;      // Unpaired/unauthenticated receiver (OLED notice).
};

class HelloProcessor {
public:
    Lease lease;
    HelloStats stats;
    ChallengeState challenge;

    void begin(uint32_t nowMs) { challenge.init(nowMs); }

    bool paired() const {
        for (const Credential &c : creds_)
            if (c.valid)
                return true;
        return false;
    }
    const Credential &credential(int slot) const { return creds_[slot]; }

    // Replaces the credential set (pair/forget). Replay state follows the
    // receiver_id. The lease survives only if it is still authorized under the
    // new set (an open lease never survives the device becoming paired).
    void setCredentials(const Credential *creds, size_t count) {
        Credential next[MAX_CREDENTIALS];
        ReplayState nextReplay[MAX_CREDENTIALS];
        for (size_t i = 0; i < MAX_CREDENTIALS && i < count; ++i) {
            next[i] = creds[i];
            if (!next[i].valid)
                continue;
            const int old = find(next[i].receiverId);
            if (old >= 0)
                nextReplay[i] = replay_[old];
        }
        int leaseSlot = -1;
        if (lease.active && lease.authenticated)
            for (size_t i = 0; i < MAX_CREDENTIALS; ++i)
                if (next[i].valid && constantTimeEqual(next[i].receiverId, lease.receiverId, 16))
                    leaseSlot = int(i);
        memcpy(creds_, next, sizeof(creds_));
        memcpy(replay_, nextReplay, sizeof(replay_));
        if (lease.active && (!lease.authenticated || leaseSlot < 0))
            lease.active = false;
        else if (lease.active)
            lease.slot = int8_t(leaseSlot);
    }

    void dropLease() { lease.active = false; }

    void tick(uint32_t nowMs) {
        challenge.tick(nowMs);
        if (lease.active && nowMs - lease.lastHelloMs > HELLO_LEASE_MS)
            lease.active = false;
    }

    const uint8_t *audioKey() const {
        return lease.active && lease.slot >= 0 ? creds_[lease.slot].audio : nullptr;
    }

    HelloResponse handle(const uint8_t *d, size_t n, uint32_t ip, uint16_t srcPort,
                         uint32_t nowMs, const DeviceContext &ctx) {
        HelloResponse r;
        if (n == HELLO_V1_SIZE && memcmp(d, "VYHL", 4) == 0 && d[4] == 1)
            return handleV1(d, n, ip, srcPort, nowMs, r);
        HelloV2 h;
        if (n != HELLO_V2_SIZE || !parseHelloV2(d, n, h) || srcPort != h.port) {
            ++stats.helloInvalid;
            return r;
        }
        if (!paired()) {
            // Open mode: accepted as open, tag ignored, untagged ACK, no challenge.
            return leaseV2(h, ip, nowMs, ctx, -1, nullptr, r);
        }
        if (allZero(h.receiverId, 16))
            return unauthorized(h, ip, nowMs, ctx, r);
        const int slot = find(h.receiverId);
        if (slot < 0 || !helloV2TagValid(d, creds_[slot].udp))
            return unauthorized(h, ip, nowMs, ctx, r);
        const uint8_t *key = creds_[slot].udp;
        if (!challenge.accepts(h.challenge)) {
            AckV2 a = baseAck(h, AckStatus::Challenge, ctx, true, false);
            encodeAckV2(a, key, r.data);
            r.length = ACK_V2_SIZE;
            ++stats.challengesSent;
            return r;
        }
        if (!replay_[slot].accept(h.token, h.counter, nowMs)) {
            ++stats.helloReplays; // Stale counter or retired token: dropped silently.
            return r;
        }
        return leaseV2(h, ip, nowMs, ctx, slot, key, r);
    }

private:
    Credential creds_[MAX_CREDENTIALS];
    ReplayState replay_[MAX_CREDENTIALS];
    RejectLimiter limiter_;

    int find(const uint8_t *receiverId) const {
        int found = -1;
        for (size_t i = 0; i < MAX_CREDENTIALS; ++i)
            if (creds_[i].valid && constantTimeEqual(creds_[i].receiverId, receiverId, 16) &&
                found < 0)
                found = int(i);
        return found;
    }

    void accepted(uint32_t nowMs) {
        if (lease.active && lease.lastHelloMs) {
            const uint32_t gap = nowMs - lease.lastHelloMs;
            if (gap > stats.maxHelloGapMs)
                stats.maxHelloGapMs = gap;
        }
        ++stats.hellos;
    }

    HelloResponse &handleV1(const uint8_t *d, size_t n, uint32_t ip, uint16_t srcPort,
                            uint32_t nowMs, HelloResponse &r) {
        HelloInfo h;
        if (!parseHello(d, n, h) || srcPort != h.port) {
            ++stats.helloInvalid;
            return r;
        }
        if (paired()) {
            ++stats.helloRejectedV1; // Dropped silently: v1 only in open mode.
            return r;
        }
        if (lease.active && lease.ip != ip)
            return r; // Another receiver holds the lease (existing v1 rule).
        const bool sameHolder = lease.active && lease.port == h.port && lease.token == h.token;
        if (sameHolder && lease.version == 2)
            return r; // v1 HELLO from the v2 holder is ignored.
        r.newSession = !sameHolder;
        accepted(nowMs);
        lease.active = true;
        lease.ip = ip;
        lease.port = h.port;
        lease.token = h.token;
        lease.version = 1;
        lease.caps = 0;
        lease.slot = -1;
        lease.authenticated = false;
        lease.format = WireFormat::S16LE;
        lease.audioTag = false;
        lease.lastHelloMs = nowMs;
        memset(lease.receiverId, 0, sizeof(lease.receiverId));
        r.length = buildAck(d, r.data);
        return r;
    }

    AckV2 baseAck(const HelloV2 &h, AckStatus status, const DeviceContext &ctx, bool tagged,
                  bool isLeaseHolder) const {
        AckV2 a;
        a.status = status;
        a.port = h.port;
        a.token = h.token;
        a.counter = h.counter;
        if (status == AckStatus::Unauthorized) {
            a.flags = DEV_PAIRED;
            return a; // No boot_id / session / ctl_seq / challenge leak.
        }
        a.bootId = ctx.bootId;
        a.flags = uint8_t((paired() ? DEV_PAIRED : 0) |
                          (ctx.streamRequested ? DEV_STREAM_REQUESTED : 0) |
                          (ctx.pairWindowOpen ? DEV_PAIR_WINDOW_OPEN : 0));
        if (tagged) {
            a.ctlSeq = ctx.ctlSeq;
            memcpy(a.challenge, challenge.current, CHALLENGE_BYTES);
        }
        if (status == AckStatus::Ok && isLeaseHolder) {
            a.format = uint8_t(lease.format);
            if (lease.audioTag)
                a.flags |= DEV_AUDIO_TAG;
            if (ctx.streaming) {
                a.flags |= DEV_STREAMING;
                a.session = ctx.session;
            }
        }
        return a;
    }

    HelloResponse &unauthorized(const HelloV2 &h, uint32_t ip, uint32_t nowMs,
                                const DeviceContext &ctx, HelloResponse &r) {
        ++stats.helloRejected;
        r.rejected = true;
        if (!limiter_.allow(ip, nowMs)) {
            ++stats.rejectRepliesSuppressed;
            return r;
        }
        encodeAckV2(baseAck(h, AckStatus::Unauthorized, ctx, false, false), nullptr, r.data);
        r.length = ACK_V2_SIZE;
        return r;
    }

    HelloResponse &leaseV2(const HelloV2 &h, uint32_t ip, uint32_t nowMs, const DeviceContext &ctx,
                           int slot, const uint8_t *key, HelloResponse &r) {
        const bool authenticated = slot >= 0;
        bool take = !lease.active;
        if (lease.active) {
            if (lease.ip == ip)
                take = true; // Refresh, v1->v2 upgrade, or same-IP replacement.
            else if (authenticated && lease.authenticated && lease.slot == slot &&
                     nowMs - lease.lastHelloMs >= LEASE_TAKEOVER_MS)
                take = true; // Same paired Mac on a new DHCP address.
        }
        if (!take) {
            ++stats.busy;
            encodeAckV2(baseAck(h, AckStatus::Busy, ctx, authenticated, false), key, r.data);
            r.length = ACK_V2_SIZE;
            return r;
        }
        const WireFormat format = selectWireFormat(h.caps, ctx.allowS24);
        const bool audioTag = authenticated && ctx.allowAudioTag && (h.caps & CAP_AUDIO_TAG);
        const bool sameHolder = lease.active && lease.ip == ip && lease.port == h.port &&
                                lease.token == h.token && lease.slot == slot;
        r.newSession = !sameHolder || lease.version != 2 || lease.format != format ||
                       lease.audioTag != audioTag;
        accepted(nowMs);
        lease.active = true;
        lease.ip = ip;
        lease.port = h.port;
        lease.token = h.token;
        lease.version = 2;
        lease.caps = h.caps;
        lease.slot = int8_t(slot);
        lease.authenticated = authenticated;
        lease.format = format;
        lease.audioTag = audioTag;
        lease.lastHelloMs = nowMs;
        memcpy(lease.receiverId, h.receiverId, 16);
        DeviceContext reported = ctx;
        if (r.newSession)
            reported.streaming = false; // The next block starts a new session.
        encodeAckV2(baseAck(h, AckStatus::Ok, reported, authenticated, true), key, r.data);
        r.length = ACK_V2_SIZE;
        return r;
    }
};
