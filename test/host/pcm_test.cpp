#include "pcm.h"
#include <cassert>
int main() {
    const uint8_t frames[] = {0x56, 0x34, 0x12, 0xaa, 0xcb, 0xed, 0xff, 0xff, 0x7f,
                              0,    0,    0x80, 0xff, 0xff, 0xff, 0,    0,    0};
    const int32_t expected[] = {0x123456, -0x123456, 8388607, -8388608, -1, 0};
    for (int i = 0; i < 6; ++i)
        assert(decode24(frames + 3 * i) == expected[i]);
    assert(pcm16Unity(8388607) == 32767);
    assert(pcm16Unity(-8388608) == -32768);
    assert(pcm16Unity(-1) == 0);
    assert(pcm16Unity(127) == 0);
    assert(pcm16Unity(128) == 1);
    assert(pcm16Unity(-128) == -1);
    assert(pcm16WithGain(0x400000, 32768) == 16384);
    assert(pcm16WithGain(-0x400000, 32768) == -16384);
    assert(pcm16WithGain(0x200000, 55011) == 13753); // +4.5 dB (legacy v0.12 step).
    assert(pcm16WithGain(0x200000, 65536) == 16384); // +6 dB diagnostic maximum.
    assert(pcm16WithGain(0x400000, 46341) == 23171); // +3 dB fallback step.
    assert(pcm16WithGain(0x400000, 16423) == 8212);
    bool clipped = false;
    assert(pcm16WithGain(PCM24_MAX, 65536, &clipped) == 32767);
    assert(clipped);
    // Exercise every signed 24-bit value, including all negative boundaries.
    for (int32_t v = -8388608; v <= 8388607; ++v) {
        uint32_t u = uint32_t(v);
        uint8_t bytes[] = {uint8_t(u), uint8_t(u >> 8), uint8_t(u >> 16)};
        assert(decode24(bytes) == v);
    }
}
