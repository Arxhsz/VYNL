#pragma once
// SHA-256 / HMAC-SHA256 / HKDF-SHA256 (contract §2.2), hex helpers and
// constant-time compare. Firmware: mbedTLS SHA-256 on the C6 accelerator with
// stack contexts (no heap per call, safe from any task). Host tests: portable
// SHA-256. HMAC and HKDF are implemented here once for both, so the host test
// vectors exercise exactly the code the device runs above the hash layer.
#include <stddef.h>
#include <stdint.h>
#include <string.h>

#if defined(ARDUINO) || defined(ESP_PLATFORM)
#include <mbedtls/sha256.h>
class Sha256 {
public:
    Sha256() {
        mbedtls_sha256_init(&ctx_);
        mbedtls_sha256_starts(&ctx_, 0);
    }
    ~Sha256() { mbedtls_sha256_free(&ctx_); }
    void update(const void *data, size_t n) {
        if (n)
            mbedtls_sha256_update(&ctx_, static_cast<const unsigned char *>(data), n);
    }
    void finish(uint8_t out[32]) { mbedtls_sha256_finish(&ctx_, out); }
    Sha256(const Sha256 &) = delete;
    Sha256 &operator=(const Sha256 &) = delete;

private:
    mbedtls_sha256_context ctx_;
};
#else
#include "sha256_portable.h"
class Sha256 {
public:
    void update(const void *data, size_t n) { ctx_.update(data, n); }
    void finish(uint8_t out[32]) { ctx_.finish(out); }

private:
    PortableSha256 ctx_;
};
#endif

struct ByteSpan {
    const uint8_t *data;
    size_t size;
};
inline ByteSpan span(const void *data, size_t size) {
    return {static_cast<const uint8_t *>(data), size};
}
// ASCII label without terminator (contract: labels have no NUL).
template <size_t N> inline ByteSpan label(const char (&text)[N]) { return span(text, N - 1); }

inline void sha256(const ByteSpan *parts, size_t count, uint8_t out[32]) {
    Sha256 h;
    for (size_t i = 0; i < count; ++i)
        h.update(parts[i].data, parts[i].size);
    h.finish(out);
}

// RFC 2104 HMAC-SHA256 over the concatenation of parts.
inline void hmacSha256(const uint8_t *key, size_t keyLength, const ByteSpan *parts, size_t count,
                       uint8_t out[32]) {
    uint8_t block[64] = {};
    if (keyLength > 64) {
        Sha256 k;
        k.update(key, keyLength);
        k.finish(block);
    } else {
        memcpy(block, key, keyLength);
    }
    uint8_t pad[64];
    for (int i = 0; i < 64; ++i)
        pad[i] = block[i] ^ 0x36;
    uint8_t inner[32];
    {
        Sha256 h;
        h.update(pad, 64);
        for (size_t i = 0; i < count; ++i)
            h.update(parts[i].data, parts[i].size);
        h.finish(inner);
    }
    for (int i = 0; i < 64; ++i)
        pad[i] = block[i] ^ 0x5c;
    Sha256 o;
    o.update(pad, 64);
    o.update(inner, 32);
    o.finish(out);
    memset(block, 0, sizeof(block));
    memset(pad, 0, sizeof(pad));
    memset(inner, 0, sizeof(inner));
}

// HKDF-SHA256 with L = 32 (one block): PRK = HMAC(salt, IKM);
// OKM = HMAC(PRK, info || 0x01). info is given as parts.
inline void hkdfSha256_32(const uint8_t *ikm, size_t ikmLength, const uint8_t *salt,
                          size_t saltLength, const ByteSpan *info, size_t infoCount,
                          uint8_t out[32]) {
    uint8_t prk[32];
    const ByteSpan ikmPart = span(ikm, ikmLength);
    hmacSha256(salt, saltLength, &ikmPart, 1, prk);
    ByteSpan parts[8];
    size_t n = 0;
    for (size_t i = 0; i < infoCount && n < 7; ++i)
        parts[n++] = info[i];
    static const uint8_t one = 0x01;
    parts[n++] = span(&one, 1);
    hmacSha256(prk, sizeof(prk), parts, n, out);
    memset(prk, 0, sizeof(prk));
}

// Constant time for equal lengths: no early exit on mismatch.
inline bool constantTimeEqual(const uint8_t *a, const uint8_t *b, size_t n) {
    uint8_t diff = 0;
    for (size_t i = 0; i < n; ++i)
        diff |= uint8_t(a[i] ^ b[i]);
    return diff == 0;
}

inline bool allZero(const uint8_t *p, size_t n) {
    uint8_t acc = 0;
    for (size_t i = 0; i < n; ++i)
        acc |= p[i];
    return acc == 0;
}

inline void secureZero(void *p, size_t n) {
    volatile uint8_t *v = static_cast<volatile uint8_t *>(p);
    while (n--)
        *v++ = 0;
}

// Lowercase hex output; out must hold 2*n+1 bytes.
inline void toHex(const uint8_t *data, size_t n, char *out) {
    static const char digits[] = "0123456789abcdef";
    for (size_t i = 0; i < n; ++i) {
        out[i * 2] = digits[data[i] >> 4];
        out[i * 2 + 1] = digits[data[i] & 15];
    }
    out[n * 2] = '\0';
}

inline int hexNibble(char c) {
    if (c >= '0' && c <= '9')
        return c - '0';
    if (c >= 'a' && c <= 'f')
        return c - 'a' + 10;
    if (c >= 'A' && c <= 'F')
        return c - 'A' + 10;
    return -1;
}

// Case-insensitive; requires exactly 2*n hex characters followed by NUL.
inline bool fromHex(const char *text, uint8_t *out, size_t n) {
    if (!text)
        return false;
    for (size_t i = 0; i < n; ++i) {
        const int hi = hexNibble(text[i * 2]);
        if (hi < 0)
            return false;
        const int lo = hexNibble(text[i * 2 + 1]);
        if (lo < 0)
            return false;
        out[i] = uint8_t((hi << 4) | lo);
    }
    return text[n * 2] == '\0';
}

// Platform hooks implemented by the firmware (crypto_device.cpp) and by the
// host tests. secureRandom: esp_fill_random on the device.
void secureRandom(uint8_t *out, size_t n);
