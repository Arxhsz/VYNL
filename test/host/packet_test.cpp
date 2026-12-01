// Wire-format tests: S16LE (format 1) and S24LE (format 2) packets, HELLO/ACK.
#include "hello.h"
#include "packet.h"

#include <cassert>
#include <cstring>
#include <vector>

namespace {
constexpr size_t FRAMES = 240;

std::vector<int32_t> testSignal() {
    std::vector<int32_t> samples(FRAMES * 2);
    uint32_t state = 0xC0FFEE;
    for (size_t i = 0; i < samples.size(); ++i) {
        state = state * 1664525U + 1013904223U;
        samples[i] = int32_t(state & 0x00FFFFFFU) - 0x00800000;
    }
    samples[0] = PCM24_MAX;
    samples[1] = PCM24_MIN;
    samples[2] = -1;
    samples[3] = 0;
    return samples;
}

void headerTests() {
    uint8_t h[VYNL_HEADER_SIZE];
    writeAudioHeader(h, 1, WireFormat::S24LE, 0x01020304, 0xA0B0C0D0, 48000, FRAMES);
    const uint8_t expected[VYNL_HEADER_SIZE] = {'V', 'Y', 'N', 'L', 1, 2, 2, 24,
                                                1, 2, 3, 4, 0xA0, 0xB0, 0xC0, 0xD0,
                                                0, 0, 0xBB, 0x80, 0, 240, 0, 0};
    assert(memcmp(h, expected, sizeof(h)) == 0);
    writeAudioHeader(h, 1, WireFormat::S16LE, 1, 2, 48000, FRAMES);
    assert(h[4] == 1 && h[6] == 1 && h[7] == 24 && h[5] == 2 && h[22] == 0 && h[23] == 0);
    writeAudioHeader(h, 2, WireFormat::S16LE, 1, 2, 48000, FRAMES, PKT_FLAG_TAG);
    assert(h[4] == 2 && h[22] == 0 && h[23] == 1);
    assert(wirePayloadBytes(WireFormat::S16LE, FRAMES) == 960);
    assert(wirePayloadBytes(WireFormat::S24LE, FRAMES) == 1440);
    assert(VYNL_HEADER_SIZE + wirePayloadBytes(WireFormat::S24LE, FRAMES) + 28 <= 1500);
}

void s24Tests() {
    const std::vector<int32_t> in = testSignal();
    std::vector<uint8_t> out(1440, 0xAA);
    EncodeResult r;
    // RAW S24 is bit-exact: decoding the payload reproduces every ADC word.
    assert(encodeAudioPayload(in.data(), in.size(), WireFormat::S24LE, AudioMode::Raw, 32768,
                              out.data(), r) == 1440);
    for (size_t i = 0; i < in.size(); ++i)
        assert(decode24(out.data() + i * 3) == in[i]);
    assert(r.peak == 8388608U && r.clipped == 0);
    // Explicit little-endian byte order.
    assert(out[0] == 0xFF && out[1] == 0xFF && out[2] == 0x7F);
    assert(out[3] == 0x00 && out[4] == 0x00 && out[5] == 0x80);
    assert(out[6] == 0xFF && out[7] == 0xFF && out[8] == 0xFF);

    // NORMAL at 0 dB is identical to RAW.
    std::vector<uint8_t> normal(1440);
    EncodeResult rn;
    encodeAudioPayload(in.data(), in.size(), WireFormat::S24LE, AudioMode::Normal, 32768,
                       normal.data(), rn);
    assert(normal == out && rn.clipped == 0);

    // +6 dB saturates at 24-bit full scale and counts clips.
    EncodeResult rg;
    encodeAudioPayload(in.data(), in.size(), WireFormat::S24LE, AudioMode::Normal, 65536,
                       normal.data(), rg);
    assert(decode24(normal.data()) == PCM24_MAX && decode24(normal.data() + 3) == PCM24_MIN);
    assert(rg.clipped >= 2);
    assert(decode24(normal.data() + 6) == -2); // -1 * 2, no clip.

    // DIGITAL_ZERO: literal zeros of the full S24 payload length.
    EncodeResult rz;
    assert(encodeAudioPayload(in.data(), in.size(), WireFormat::S24LE, AudioMode::DigitalZero,
                              32768, out.data(), rz) == 1440);
    for (uint8_t b : out)
        assert(b == 0);
    assert(rz.peak == 0 && rz.clipped == 0);
}

void s16Tests() {
    const std::vector<int32_t> in = testSignal();
    std::vector<uint8_t> out(960);
    EncodeResult r;
    assert(encodeAudioPayload(in.data(), in.size(), WireFormat::S16LE, AudioMode::Raw, 32768,
                              out.data(), r) == 960);
    uint32_t peak = 0;
    for (size_t i = 0; i < in.size(); ++i) {
        const int16_t expected = pcmForMode(in[i], AudioMode::Raw, 32768);
        const int16_t got = int16_t(uint16_t(out[i * 2]) | uint16_t(out[i * 2 + 1]) << 8);
        assert(got == expected);
        const uint32_t m = expected < 0 ? uint32_t(-int32_t(expected)) : uint32_t(expected);
        peak = m > peak ? m : peak;
    }
    assert(r.peak == peak && r.peak == 32768);
    EncodeResult rz;
    encodeAudioPayload(in.data(), in.size(), WireFormat::S16LE, AudioMode::DigitalZero, 65536,
                       out.data(), rz);
    for (uint8_t b : out)
        assert(b == 0);
}

void helloTests() {
    uint8_t hello[HELLO_MAX_SIZE] = {'V', 'Y', 'H', 'L', 1, 0, 0x13, 0x8C, 0xDE, 0xAD, 0xBE, 0xEF};
    HelloInfo info;
    assert(parseHello(hello, 12, info));
    assert(info.port == 5004 && info.token == 0xDEADBEEF && info.capabilities == 0);
    assert(!parseHello(hello, 11, info));
    assert(!parseHello(hello, 13, info)); // v1 is exactly 12 bytes (v2 is hello_v2.h).
    uint8_t bad[12];
    memcpy(bad, hello, 12);
    bad[4] = 2;
    assert(!parseHello(bad, 12, info));
    memcpy(bad, hello, 12);
    bad[5] = 1;
    assert(!parseHello(bad, 12, info));
    memcpy(bad, hello, 12);
    bad[6] = 0x03;
    bad[7] = 0xFF; // Port 1023.
    assert(!parseHello(bad, 12, info));
    memcpy(bad, hello, 12);
    bad[0] = 'X';
    assert(!parseHello(bad, 12, info));

    uint8_t ack[HELLO_V1_SIZE];
    assert(buildAck(hello, ack) == 12);
    assert(memcmp(ack, "VYOK", 4) == 0 && memcmp(ack + 4, hello + 4, 8) == 0);

    // S24 only when both the policy and the receiver allow it.
    assert(selectWireFormat(0, false) == WireFormat::S16LE);
    assert(selectWireFormat(0, true) == WireFormat::S16LE);
    assert(selectWireFormat(RECEIVER_CAP_S24LE, false) == WireFormat::S16LE);
    assert(selectWireFormat(RECEIVER_CAP_S24LE, true) == WireFormat::S24LE);
}
} // namespace

int main() {
    headerTests();
    s24Tests();
    s16Tests();
    helloTests();
}
