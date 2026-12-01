// HELLO/ACK v1+v2 processor: open-mode rules, authentication, challenge
// rotation, replay rejection, reject rate limiting and lease rules.
#include "hello_v2.h"
#include "host_platform.h"
#include "pairing_protocol.h"

#include <cassert>
#include <cstring>

namespace {
constexpr uint32_t MAC_A = 0x3201A8C0; // 192.168.1.50 as stored in sockaddr_in
constexpr uint32_t MAC_B = 0x3301A8C0;

struct Rx {
    uint8_t id[16] = {};
    uint8_t udp[32] = {};
    bool keyed = false;
    uint32_t token = 0x12345678;
    uint32_t counter = 0;
    uint16_t port = 5004;
    uint8_t caps = 0;
    uint8_t challenge[8] = {};

    void hello(uint8_t out[56]) {
        HelloV2 h;
        h.caps = caps;
        h.port = port;
        h.token = token;
        memcpy(h.receiverId, id, 16);
        h.counter = ++counter;
        memcpy(h.challenge, challenge, 8);
        encodeHelloV2(h, keyed ? udp : nullptr, out);
    }
};

Credential credentialFor(const uint8_t *key, uint8_t idFirst, Rx &rx) {
    DerivedKeys d;
    deriveKeys(key, d);
    Credential c;
    c.valid = true;
    for (int i = 0; i < 16; ++i)
        c.receiverId[i] = uint8_t(idFirst + i);
    memcpy(c.udp, d.udp, 32);
    memcpy(c.audio, d.audio, 32);
    memcpy(rx.id, c.receiverId, 16);
    memcpy(rx.udp, d.udp, 32);
    rx.keyed = true;
    return c;
}

AckV2 parseAck(const uint8_t *a) {
    AckV2 r;
    assert(memcmp(a, "VYOK", 4) == 0 && a[4] == 2);
    r.status = AckStatus(a[5]);
    r.port = getBE16(a + 6);
    r.token = getBE32(a + 8);
    r.format = a[12];
    r.flags = a[13];
    r.ctlSeq = getBE16(a + 14);
    r.bootId = getBE32(a + 16);
    r.session = getBE32(a + 20);
    r.counter = getBE32(a + 24);
    memcpy(r.challenge, a + 28, 8);
    return r;
}

bool tagValid(const uint8_t *ack, const uint8_t *key) {
    uint8_t expected[16];
    truncatedTag(key, ack, expected);
    return memcmp(expected, ack + 40, 16) == 0;
}

DeviceContext ctx() {
    DeviceContext c;
    c.bootId = 0xCAFEBABE;
    c.ctlSeq = 7;
    return c;
}

void openModeTests() {
    HelloProcessor p;
    p.begin(0);
    const DeviceContext c = ctx();
    uint8_t v1[12] = {'V', 'Y', 'H', 'L', 1, 0, 0x13, 0x8C, 0x12, 0x34, 0x56, 0x78};
    HelloResponse r = p.handle(v1, 12, MAC_A, 5004, 100, c);
    assert(r.length == 12 && memcmp(r.data, "VYOK", 4) == 0 && memcmp(r.data + 4, v1 + 4, 8) == 0);
    assert(r.newSession && p.lease.active && p.lease.version == 1);
    assert(p.handle(v1, 12, MAC_A, 5004, 600, c).newSession == false); // Refresh.
    assert(p.handle(v1, 12, MAC_B, 5004, 700, c).length == 0);         // Other IP ignored.
    assert(p.handle(v1, 12, MAC_A, 5005, 800, c).length == 0);         // Port spoof rejected.
    assert(p.stats.helloInvalid == 1);

    // v2 from the v1 holder (same ip/port/token) upgrades the lease.
    Rx open;
    open.caps = CAP_S24;
    uint8_t h[56];
    open.hello(h);
    r = p.handle(h, 56, MAC_A, 5004, 900, c);
    assert(r.length == 56 && r.newSession && p.lease.version == 2);
    AckV2 a = parseAck(r.data);
    assert(a.status == AckStatus::Ok && a.format == 2 && a.flags == 0 && a.ctlSeq == 0);
    assert(a.bootId == 0xCAFEBABE && a.counter == 1 && allZero(a.challenge, 8));
    assert(allZero(r.data + 40, 16)); // Untagged in open mode.
    assert(p.lease.format == WireFormat::S24LE && !p.lease.authenticated);
    // v1 from the v2 holder is ignored (no ACK).
    assert(p.handle(v1, 12, MAC_A, 5004, 1000, c).length == 0 && p.lease.version == 2);
    // Another receiver while the lease is live: v2 BUSY (untagged).
    Rx other;
    other.token = 0x0BADBEEF;
    other.hello(h);
    r = p.handle(h, 56, MAC_B, 5004, 1100, c);
    assert(r.length == 56 && parseAck(r.data).status == AckStatus::Busy);
    assert(parseAck(r.data).format == 0 && allZero(r.data + 40, 16));
    // Open mode accepts a nonzero unknown receiver_id with a garbage tag.
    Rx stale;
    for (int i = 0; i < 16; ++i)
        stale.id[i] = 0xEE;
    stale.token = 0x77777777;
    stale.caps = CAP_S24;
    stale.hello(h);
    h[45] ^= 0xFF;
    r = p.handle(h, 56, MAC_A, 5004, 1200, c);
    assert(parseAck(r.data).status == AckStatus::Ok && r.newSession); // New token: new holder.
    // Caps change on the same holder starts a new session.
    stale.caps = 0;
    stale.hello(h);
    r = p.handle(h, 56, MAC_A, 5004, 1300, c);
    assert(r.newSession && p.lease.format == WireFormat::S16LE);
    // Malformed sizes and versions.
    assert(p.handle(h, 55, MAC_A, 5004, 1400, c).length == 0);
    h[4] = 3;
    assert(p.handle(h, 56, MAC_A, 5004, 1400, c).length == 0);
    // Lease expiry.
    p.tick(1300 + HELLO_LEASE_MS + 1);
    assert(!p.lease.active);
}

void pairedTests() {
    HelloProcessor p;
    p.begin(0);
    DeviceContext c = ctx();
    uint8_t k0[32], k1[32];
    for (int i = 0; i < 32; ++i) {
        k0[i] = uint8_t(i);
        k1[i] = uint8_t(0x80 + i);
    }
    Rx mac, mac2;
    mac2.token = 0x22222222;
    Credential creds[MAX_CREDENTIALS];
    creds[0] = credentialFor(k0, 0xA0, mac);
    creds[2] = credentialFor(k1, 0xB0, mac2);

    // An open v1 lease does not survive the device becoming paired.
    uint8_t v1[12] = {'V', 'Y', 'H', 'L', 1, 0, 0x13, 0x8C, 0, 0, 0, 1};
    p.handle(v1, 12, MAC_A, 5004, 10, c);
    assert(p.lease.active);
    p.setCredentials(creds, MAX_CREDENTIALS);
    assert(p.paired() && !p.lease.active);
    // v1 is dropped silently once paired.
    assert(p.handle(v1, 12, MAC_A, 5004, 20, c).length == 0 && p.stats.helloRejectedV1 == 1);

    uint8_t h[56];
    // All-zero receiver_id: UNAUTHORIZED, untagged, no info leak, rate limited per IP.
    Rx anon;
    anon.hello(h);
    HelloResponse r = p.handle(h, 56, MAC_B, 5004, 1000, c);
    assert(r.length == 56 && r.rejected);
    AckV2 a = parseAck(r.data);
    assert(a.status == AckStatus::Unauthorized && a.flags == DEV_PAIRED && a.bootId == 0 &&
           a.session == 0 && a.ctlSeq == 0 && allZero(a.challenge, 8) && allZero(r.data + 40, 16));
    assert(a.counter == 1 && a.token == anon.token);
    anon.hello(h);
    assert(p.handle(h, 56, MAC_B, 5004, 1500, c).length == 0); // < 1 s: suppressed.
    anon.hello(h);
    assert(p.handle(h, 56, MAC_B, 5004, 2000, c).length == 56);
    // Unknown id and bad tag are UNAUTHORIZED too.
    Rx unknown;
    uint8_t k9[32] = {9};
    credentialFor(k9, 0xC0, unknown);
    unknown.hello(h);
    assert(parseAck(p.handle(h, 56, 0x01010101, 5004, 3000, c).data).status ==
           AckStatus::Unauthorized);
    mac.hello(h);
    h[50] ^= 1;
    r = p.handle(h, 56, 0x02020202, 5004, 3000, c);
    assert(parseAck(r.data).status == AckStatus::Unauthorized);
    assert(p.stats.helloRejected == 5 && !p.lease.active);

    // Good tag, no challenge yet -> CHALLENGE (tagged), no lease change.
    mac.hello(h);
    r = p.handle(h, 56, MAC_A, 5004, 4000, c);
    a = parseAck(r.data);
    assert(a.status == AckStatus::Challenge && tagValid(r.data, mac.udp) && !p.lease.active);
    assert(a.format == 0 && a.flags == DEV_PAIRED && a.ctlSeq == 7 && a.counter == mac.counter);
    assert(memcmp(a.challenge, p.challenge.current, 8) == 0 && p.stats.challengesSent == 1);
    memcpy(mac.challenge, a.challenge, 8);

    // Echoing the challenge -> OK, authenticated lease, S24 + audio tag granted.
    mac.caps = CAP_S24 | CAP_AUDIO_TAG | CAP_CONTROL;
    mac.hello(h);
    c.streamRequested = true;
    r = p.handle(h, 56, MAC_A, 5004, 4500, c);
    a = parseAck(r.data);
    assert(a.status == AckStatus::Ok && tagValid(r.data, mac.udp) && r.newSession);
    assert(a.format == 2 && a.flags == (DEV_PAIRED | DEV_AUDIO_TAG | DEV_STREAM_REQUESTED));
    assert(p.lease.active && p.lease.authenticated && p.lease.slot == 0 && p.lease.audioTag);
    assert(memcmp(p.audioKey(), creds[0].audio, 32) == 0);
    // While streaming, the ACK reports STREAMING and the session.
    c.streaming = true;
    c.session = 0x0BADF00D;
    mac.hello(h);
    r = p.handle(h, 56, MAC_A, 5004, 5000, c);
    a = parseAck(r.data);
    assert(!r.newSession && (a.flags & DEV_STREAMING) && a.session == 0x0BADF00D);

    // Replays: the same bytes again, and an older counter, are dropped silently.
    const uint32_t replays = p.stats.helloReplays;
    assert(p.handle(h, 56, MAC_A, 5004, 5100, c).length == 0);
    uint8_t old[56];
    const uint32_t saved = mac.counter;
    mac.counter = 2;
    mac.hello(old);
    mac.counter = saved;
    assert(p.handle(old, 56, MAC_A, 5004, 5200, c).length == 0);
    assert(p.stats.helloReplays == replays + 2);
    // A restarted receiver (new token) may restart its counter.
    mac.token = 0x55555555;
    mac.counter = 0;
    mac.hello(h);
    r = p.handle(h, 56, MAC_A, 5004, 5300, c);
    assert(parseAck(r.data).status == AckStatus::Ok && r.newSession);

    // Challenge rotation: previous challenge accepted for one more period.
    p.tick(4000 + CHALLENGE_ROTATE_MS + 1);
    mac.hello(h);
    r = p.handle(h, 56, MAC_A, 5004, 34100, c);
    assert(parseAck(r.data).status == AckStatus::Ok);
    assert(memcmp(parseAck(r.data).challenge, mac.challenge, 8) != 0); // ACK carries the new one.
    p.tick(4000 + 2 * CHALLENGE_ROTATE_MS + 2);
    mac.hello(h);
    r = p.handle(h, 56, MAC_A, 5004, 64100, c);
    a = parseAck(r.data);
    assert(a.status == AckStatus::Challenge); // Two rotations old: rejected.
    memcpy(mac.challenge, a.challenge, 8);
    mac.hello(h);
    assert(parseAck(p.handle(h, 56, MAC_A, 5004, 64200, c).data).status == AckStatus::Ok);

    // A second paired receiver on another IP while the lease is live: BUSY, tagged with its key.
    mac2.hello(h);
    r = p.handle(h, 56, MAC_B, 5004, 64300, c);
    memcpy(mac2.challenge, parseAck(r.data).challenge, 8);
    mac2.hello(h);
    r = p.handle(h, 56, MAC_B, 5004, 64400, c);
    assert(parseAck(r.data).status == AckStatus::Busy && tagValid(r.data, mac2.udp));
    assert(p.lease.slot == 0);

    // Same Mac on a new DHCP address: BUSY within 3 s, takeover after.
    mac.hello(h);
    r = p.handle(h, 56, MAC_B, 5004, 64200 + 1000, c);
    assert(parseAck(r.data).status == AckStatus::Busy && p.lease.ip == MAC_A);
    mac.hello(h);
    r = p.handle(h, 56, MAC_B, 5004, 64200 + LEASE_TAKEOVER_MS, c);
    assert(parseAck(r.data).status == AckStatus::Ok && r.newSession && p.lease.ip == MAC_B);

    // Forget one receiver: the lease of a forgotten receiver is dropped,
    // others survive; replay state follows receiver_id.
    Credential onlySecond[MAX_CREDENTIALS];
    onlySecond[1] = creds[2];
    p.setCredentials(onlySecond, MAX_CREDENTIALS);
    assert(!p.lease.active && p.paired());
    // Forget all: open mode again, v1 accepted.
    p.setCredentials(nullptr, 0);
    assert(!p.paired());
    v1[11] = 9;
    assert(p.handle(v1, 12, MAC_A, 5004, 70000, c).length == 12);
}

// Reviewer scenario: a captured HELLO from the previous receiver token must not
// be re-accepted after the receiver restarted with a new token, while a real
// restart (new token, fresh CHALLENGE round trip) still recovers immediately.
void tokenReplayTests() {
    HelloProcessor p;
    p.begin(0);
    DeviceContext c = ctx();
    uint8_t k0[32] = {1};
    Rx mac;
    Credential cred = credentialFor(k0, 0x40, mac);
    p.setCredentials(&cred, 1);
    memcpy(mac.challenge, p.challenge.current, 8);
    mac.token = 111;
    mac.counter = 49;
    uint8_t t1[56], h[56];
    mac.hello(t1); // Captured by an attacker.
    HelloResponse r = p.handle(t1, 56, MAC_A, 5004, 100, c);
    assert(r.length == 56 && r.newSession && p.lease.token == 111);

    // Receiver restarts: new token, stale challenge -> CHALLENGE, then OK.
    Rx again = mac;
    again.token = 222;
    again.counter = 0;
    memset(again.challenge, 0, 8);
    again.hello(h);
    r = p.handle(h, 56, MAC_A, 5004, 500, c);
    assert(parseAck(r.data).status == AckStatus::Challenge);
    memcpy(again.challenge, parseAck(r.data).challenge, 8);
    again.hello(h);
    r = p.handle(h, 56, MAC_A, 5004, 600, c);
    assert(parseAck(r.data).status == AckStatus::Ok && r.newSession && p.lease.token == 222);

    // Replaying T1 (challenge still valid) is dropped, counted, and does not restart.
    const uint32_t replays = p.stats.helloReplays;
    for (uint32_t t = 700; t < 2 * CHALLENGE_ROTATE_MS; t += 1000) {
        r = p.handle(t1, 56, MAC_A, 5004, t, c);
        assert(r.length == 0 && !r.newSession && p.lease.token == 222);
        again.hello(h);
        r = p.handle(h, 56, MAC_A, 5004, t + 500, c);
        assert(parseAck(r.data).status == AckStatus::Ok && !r.newSession);
        if (t + 1000 >= CHALLENGE_ROTATE_MS && t < CHALLENGE_ROTATE_MS)
            p.tick(t + 600); // One rotation: T1's challenge becomes "previous", still valid.
    }
    assert(p.stats.helloReplays > replays + 50);
    assert(p.challenge.accepts(t1 + 32)); // The replay was refused on the token, not the challenge.

    // A further genuine restart (third token) still recovers immediately.
    Rx third = again;
    third.token = 333;
    third.counter = 0;
    third.hello(h);
    r = p.handle(h, 56, MAC_A, 5004, 2 * CHALLENGE_ROTATE_MS, c);
    assert(parseAck(r.data).status == AckStatus::Ok && r.newSession && p.lease.token == 333);
    // ...and the second token's HELLOs cannot flip it back either.
    again.hello(h);
    r = p.handle(h, 56, MAC_A, 5004, 2 * CHALLENGE_ROTATE_MS + 100, c);
    assert(r.length == 0 && p.lease.token == 333);
}

void limiterTests() {
    RejectLimiter l;
    for (uint32_t ip = 1; ip <= 8; ++ip)
        assert(l.allow(ip, 100 + ip));
    assert(!l.allow(3, 500));
    assert(l.allow(9, 600));          // Evicts the least recent (ip 1).
    assert(l.allow(1, 700));          // ip 1 was evicted, so it is new again.
    assert(!l.allow(9, 700) && l.allow(9, 1600));
}

void replayTests() {
    ReplayState r;
    assert(r.accept(1, 5, 0) && !r.accept(1, 5, 0) && !r.accept(1, 4, 0) && r.accept(1, 6, 0));
    assert(r.accept(2, 1, 100) && !r.accept(2, 1, 100)); // Token change resets the counter.
    // The superseded token is retired: even a higher counter cannot flip back.
    assert(!r.accept(1, 7, 200) && !r.accept(1, 1000, RETIRED_TOKEN_HOLD_MS + 99));
    assert(r.accept(2, 2, 300) && r.accept(3, 1, 400)); // New tokens still accepted.
    assert(!r.accept(2, 3, 500) && !r.accept(1, 9, 500));
    // After the hold (all captured challenges dead) the old token is usable again.
    assert(r.accept(1, 1, 100 + RETIRED_TOKEN_HOLD_MS));
    // The ring keeps the last RETIRED_TOKENS tokens.
    ReplayState q;
    for (uint32_t t = 10; t < 10 + RETIRED_TOKENS + 1; ++t)
        assert(q.accept(t, 1, 1000));
    for (uint32_t t = 10; t < 10 + RETIRED_TOKENS; ++t)
        assert(!q.accept(t, 5, 1000));
    ChallengeState c;
    c.init(0);
    uint8_t first[8];
    memcpy(first, c.current, 8);
    assert(c.accepts(first) && !c.tick(CHALLENGE_ROTATE_MS - 1));
    assert(c.tick(CHALLENGE_ROTATE_MS) && c.accepts(first) && c.accepts(c.current));
    assert(c.tick(2 * CHALLENGE_ROTATE_MS) && !c.accepts(first));
    const uint8_t zero[8] = {};
    assert(!c.accepts(zero));
}
} // namespace

int main() {
    openModeTests();
    pairedTests();
    tokenReplayTests();
    limiterTests();
    replayTests();
}
