#pragma once
// Host implementations of the firmware platform hooks (crypto.h / dh.h):
// a deterministic, scriptable secureRandom() and a portable 2048-bit
// Montgomery modexp. Include from exactly one translation unit per test.
#include "crypto.h"
#include "dh.h"

#include <cstdint>
#include <cstring>
#include <deque>
#include <vector>

namespace host_platform {
// Queued bytes are returned first (to replay §9 vectors through the real
// state machines); afterwards a fixed xorshift stream is used.
inline std::deque<uint8_t> &queued() {
    static std::deque<uint8_t> q;
    return q;
}
inline void queue(const uint8_t *data, size_t n) {
    for (size_t i = 0; i < n; ++i)
        queued().push_back(data[i]);
}

constexpr int LIMBS = 64; // 2048 / 32
using Big = uint32_t[LIMBS];

inline void fromBytes(const uint8_t *be, size_t n, Big out) {
    memset(out, 0, sizeof(Big));
    for (size_t i = 0; i < n; ++i) {
        const size_t bit = (n - 1 - i) * 8;
        out[bit / 32] |= uint32_t(be[i]) << (bit % 32);
    }
}
inline void toBytes(const Big in, uint8_t *be) {
    for (size_t i = 0; i < DH_BYTES; ++i) {
        const size_t bit = (DH_BYTES - 1 - i) * 8;
        be[i] = uint8_t(in[bit / 32] >> (bit % 32));
    }
}
inline bool geq(const Big a, const Big b) {
    for (int i = LIMBS - 1; i >= 0; --i)
        if (a[i] != b[i])
            return a[i] > b[i];
    return true;
}
inline void sub(Big a, const Big b) {
    int64_t borrow = 0;
    for (int i = 0; i < LIMBS; ++i) {
        const int64_t v = int64_t(a[i]) - b[i] - borrow;
        a[i] = uint32_t(v);
        borrow = v < 0;
    }
}
// CIOS Montgomery product: out = a * b * R^-1 mod p, R = 2^2048.
inline void montMul(const Big a, const Big b, const Big p, uint32_t pInv, Big out) {
    uint32_t t[LIMBS + 2] = {};
    for (int i = 0; i < LIMBS; ++i) {
        uint64_t carry = 0;
        for (int j = 0; j < LIMBS; ++j) {
            const uint64_t v = uint64_t(t[j]) + uint64_t(a[j]) * b[i] + carry;
            t[j] = uint32_t(v);
            carry = v >> 32;
        }
        uint64_t v = uint64_t(t[LIMBS]) + carry;
        t[LIMBS] = uint32_t(v);
        t[LIMBS + 1] = uint32_t(v >> 32);
        const uint32_t m = t[0] * pInv;
        carry = (uint64_t(t[0]) + uint64_t(m) * p[0]) >> 32;
        for (int j = 1; j < LIMBS; ++j) {
            v = uint64_t(t[j]) + uint64_t(m) * p[j] + carry;
            t[j - 1] = uint32_t(v);
            carry = v >> 32;
        }
        v = uint64_t(t[LIMBS]) + carry;
        t[LIMBS - 1] = uint32_t(v);
        t[LIMBS] = t[LIMBS + 1] + uint32_t(v >> 32);
    }
    memcpy(out, t, sizeof(Big));
    if (t[LIMBS] || geq(out, p))
        sub(out, p);
}
} // namespace host_platform

void secureRandom(uint8_t *out, size_t n) {
    static uint64_t state = 0x9E3779B97F4A7C15ull;
    for (size_t i = 0; i < n; ++i) {
        auto &q = host_platform::queued();
        if (!q.empty()) {
            out[i] = q.front();
            q.pop_front();
            continue;
        }
        state ^= state << 13;
        state ^= state >> 7;
        state ^= state << 17;
        out[i] = uint8_t(state >> 24);
    }
}

bool dhModExp(const uint8_t *base, const uint8_t *exp, size_t expLength, uint8_t *out) {
    using namespace host_platform;
    Big p, b, r2, x, one, tmp;
    fromBytes(DH_GROUP14_P, DH_BYTES, p);
    fromBytes(base, DH_BYTES, b);
    if (geq(b, p))
        return false;
    // -p^-1 mod 2^32 by Newton iteration.
    uint32_t inv = 1;
    for (int i = 0; i < 5; ++i)
        inv *= 2 - p[0] * inv;
    const uint32_t pInv = 0u - inv;
    // R^2 mod p by 4096 modular doublings of 1.
    memset(r2, 0, sizeof(Big));
    r2[0] = 1;
    for (int i = 0; i < 4096; ++i) {
        uint32_t carry = 0;
        for (int j = 0; j < LIMBS; ++j) {
            const uint32_t next = r2[j] >> 31;
            r2[j] = (r2[j] << 1) | carry;
            carry = next;
        }
        if (carry || geq(r2, p))
            sub(r2, p);
    }
    memset(one, 0, sizeof(Big));
    one[0] = 1;
    montMul(one, r2, p, pInv, x);   // x = R mod p (Montgomery 1)
    montMul(b, r2, p, pInv, tmp);   // tmp = b in Montgomery form
    for (size_t i = 0; i < expLength; ++i)
        for (int bit = 7; bit >= 0; --bit) {
            montMul(x, x, p, pInv, x);
            if ((exp[i] >> bit) & 1)
                montMul(x, tmp, p, pInv, x);
        }
    montMul(x, one, p, pInv, x);
    toBytes(x, out);
    return true;
}
