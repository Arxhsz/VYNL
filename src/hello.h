#pragma once
// Pure HELLO/ACK parsing for the UDP control channel (docs/PROTOCOL.md).
// Host-testable; the sender task calls parseHello() for every datagram.
#include "packet.h"
#include <stddef.h>
#include <stdint.h>
#include <string.h>

constexpr size_t HELLO_V1_SIZE = 12;
// Receive buffer size for control datagrams. Larger than v1 so an extended
// HELLO is read whole (and rejected cleanly) rather than silently truncated.
constexpr size_t HELLO_MAX_SIZE = 64;

// HELLO v2 `caps` bits (contract §3.2). v1 HELLOs carry none -> S16LE.
constexpr uint32_t CAP_S24 = 1u << 0;
constexpr uint32_t CAP_AUDIO_TAG = 1u << 1;
constexpr uint32_t CAP_CONTROL = 1u << 2;
constexpr uint32_t RECEIVER_CAP_S24LE = CAP_S24;

struct HelloInfo {
    uint8_t version = 0;
    uint16_t port = 0;
    uint32_t token = 0;
    uint32_t capabilities = 0;
};

inline bool parseHello(const uint8_t *data, size_t length, HelloInfo &out) {
    out = HelloInfo();
    if (length < HELLO_V1_SIZE || memcmp(data, "VYHL", 4) != 0)
        return false;
    if (data[4] != 1 || data[5] != 0)
        return false;
    // v1 is exactly 12 bytes; the 56-byte v2 form is parsed by hello_v2.h.
    if (length != HELLO_V1_SIZE)
        return false;
    out.version = data[4];
    out.port = getBE16(data + 6);
    out.token = getBE32(data + 8);
    if (out.port < 1024)
        return false;
    return true;
}

// ACK echoes the HELLO except the magic. Writes HELLO_V1_SIZE bytes.
inline size_t buildAck(const uint8_t *hello, uint8_t *ack) {
    memcpy(ack, hello, HELLO_V1_SIZE);
    memcpy(ack, "VYOK", 4);
    return HELLO_V1_SIZE;
}

// The single S24 activation hook: 24-bit transport is used only when the
// firmware policy allows it AND the current receiver advertised support.
inline WireFormat selectWireFormat(uint32_t receiverCapabilities, bool allowS24) {
    return allowS24 && (receiverCapabilities & RECEIVER_CAP_S24LE) ? WireFormat::S24LE
                                                                   : WireFormat::S16LE;
}
