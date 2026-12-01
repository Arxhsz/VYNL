#pragma once
// docs/V014_CONTRACT.md §9 test vectors, executable on both the host (test/host)
// and the device (Serial 't' prints VECTORS OK / VECTORS FAIL <name>).
// Returns nullptr on success, else the name of the first failing vector.
#include "hello_v2.h"
#include "pairing_protocol.h"

#include <new>
#include <string.h>

namespace contract_vectors {
// Large buffers live on the heap only while the self-test runs (no static RAM,
// no 4 KB on the 8 KB loop stack).
struct Workspace {
    uint8_t yr[DH_BYTES], yd[DH_BYTES], z[DH_BYTES];
    uint8_t packet[VYNL_HEADER_SIZE + 1440 + AUDIO_TAG_BYTES];
    int32_t samples[480];
};

inline bool hexIs(const uint8_t *data, size_t n, const char *expected) {
    char text[2 * 256 + 1];
    if (n > 256)
        return false;
    toHex(data, n, text);
    return strcmp(text, expected) == 0;
}
inline void fill(uint8_t *out, uint8_t first, size_t n) {
    for (size_t i = 0; i < n; ++i)
        out[i] = uint8_t(first + i);
}
inline void h256(const char *text, uint8_t out[32]) {
    const ByteSpan part = span(text, strlen(text));
    sha256(&part, 1, out);
}

constexpr const char *YR =
    "18cab659e7f922986ad2b52b001199dea6fcca3d70426be93a03c8185a88078c"
    "defac2c54eec76176a879fdff83600718cb719d885d494dae461dad0610fac1a"
    "22fb45d8ad6973837fb68b51e5c8ff6449ca4d3448f10a42776bf5fa9760c5ee"
    "38d836687490279bf213b7913ecdc4bdfd768b6252469d0cba041975b054d124"
    "03f2ac6caf4023b5d421ef53001c922b8a222bf71793a5893d9c38e5e7d6e86d"
    "496e0d76a3b738690384d485702b3918cc2e183414e07cdb476453b2c978ac4e"
    "3dec5739c2cb985aafcf43be91d1ec8148a76ab08995d8162515701683028ed9"
    "cf7f5a4dcb5a5c8bd0f1cfac023eecc55a96d2750fb8f4e227b4dda0f7a0bfdc";
constexpr const char *YD =
    "1088000e051d1b4a167983fe2530cbe479dd8c6e8be9ba61eac48088a5131cbe"
    "daf679fd62dab52b5f3fb597b142f45e8815d7bb6746f2c8be2f97aea52614e3"
    "29e3ac3ed927b3289fcb71c0fddf486fac7348d4a3b2e984734d4aa311e9c03a"
    "dcd8b3c9368dce8ffeb12f34b5669d60678a51639e296035f726e4d8aef194d9"
    "2ef0f8bcab967ab0e1f3325313b3b9539977b59881c8297fde04abbc7016670b"
    "e25719cab5f943b91c616fb93cd229224da63855f052b45d39c48752416d701a"
    "473b5dc0e32db0be992c6914dfb2d9501bb30e2369b38c7d9fb59917fa054ada"
    "a5b9085b1c440994ab77221e91393a222ae543d8f0c994d1e4a8bb800d3d64ca";

// §2.2 self-check: RFC 5869 test case 1, first 32 bytes of OKM.
inline const char *hkdfRfc5869() {
    uint8_t ikm[22], salt[13], info[10], okm[32];
    memset(ikm, 0x0b, sizeof(ikm));
    fill(salt, 0x00, sizeof(salt));
    fill(info, 0xf0, sizeof(info));
    const ByteSpan infoPart = span(info, sizeof(info));
    hkdfSha256_32(ikm, sizeof(ikm), salt, sizeof(salt), &infoPart, 1, okm);
    return hexIs(okm, 32, "3cb25f25faacd57a90434f64d0362f2a2d2d0a90cf1a5a4c5db02d56ecc4c5bf")
               ? nullptr
               : "rfc5869";
}

// §9.1 complete pairing derivation (3 modexps: Y_r, Y_d, Z).
inline const char *pairing(Workspace &w) {
    uint8_t deviceId[16], receiverId[16], nr[16], nd[16], xr[32], xd[32];
    fill(deviceId, 0x10, 16);
    fill(receiverId, 0xA0, 16);
    fill(nr, 0x20, 16);
    fill(nd, 0x30, 16);
    h256("vynl test receiver private", xr);
    h256("vynl test device private", xd);
    if (!hexIs(xr, 32, "9ce4ebc92396fd087da304cdaa8505fe4d31356bcaf2e42131a56b4cca482074"))
        return "x_r";
    if (!hexIs(xd, 32, "a55fb6a8cfd1e78d10fc26cbbfb83e4319363aa2b6f3d71833cbef485f049a09"))
        return "x_d";
    uint8_t *yr = w.yr, *yd = w.yd, *z = w.z;
    if (!dhPublic(xr, yr) || !hexIs(yr, DH_BYTES, YR))
        return "Y_r";
    if (!dhPublic(xd, yd) || !hexIs(yd, DH_BYTES, YD))
        return "Y_d";
    if (!dhPublicValid(yr) || !dhPublicValid(yd))
        return "Y range";
    if (!dhModExp(yr, xd, 32, z))
        return "Z";
    uint8_t out[32];
    const ByteSpan zPart = span(z, DH_BYTES);
    sha256(&zPart, 1, out);
    if (!hexIs(out, 32, "ebdeb30eb73e6dd40aff11b969c8a82c307db2a90017c18a5084857408071b07"))
        return "SHA256(Z)";
    pairCommit(nd, yd, yr, out);
    if (!hexIs(out, 32, "0802c295f7c6abe6e1e9f8954786a04de31bb2fdc13752a035d001facea785b9"))
        return "commit";
    uint8_t th[32], k[32];
    pairTranscript(deviceId, receiverId, yr, yd, nr, nd, th);
    if (!hexIs(th, 32, "b96995e8afb7a65c9e056f55a726171a3f2ddd8927e96968c6d35777310dc163"))
        return "TH";
    if (pairSas(th) != 587673)
        return "SAS";
    pairKey(z, nr, nd, th, k);
    if (!hexIs(k, 32, "9d981a2ea6d23bfa7e4da2292d2560cd0d71068b34f5c6c22eea858dca38bde5"))
        return "K";
    pairConfirm(k, th, false, out);
    if (!hexIs(out, 32, "6947c9780d7f214efb6d75a59ad9d4cc05a4595812d9bccc7aee05a5c0b04300"))
        return "confirm_r";
    pairConfirm(k, th, true, out);
    if (!hexIs(out, 32, "c8e745cfc912d9ab9718949dd9ad2e97050fe99c733b7e0effaf1c4d4f1d9210"))
        return "confirm_d";
    DerivedKeys d;
    deriveKeys(k, d);
    if (!hexIs(d.udp, 32, "f7187c68bdf0707b387f4109ce01216956ccc1b04b96494dad94dc9ebc58b740"))
        return "K_udp";
    if (!hexIs(d.audio, 32, "fc56c3ba729b3a4ed7bea2cd6d96f979695729b94896918c1608ad1cfa1e4395"))
        return "K_audio";
    if (!hexIs(d.bearer, 32, "6a8628f06ed40524e66bf1d6f01752de84f802d69f429851d76a4f8343520776"))
        return "bearer";
    if (!hexIs(d.fingerprint, 8, "68e701848646ecb4"))
        return "fingerprint";
    secureZero(z, DH_BYTES);
    return nullptr;
}

// §9.2 fixed K = 00..1f.
inline const char *fixedKeys(DerivedKeys &d) {
    uint8_t k[32];
    fill(k, 0, 32);
    deriveKeys(k, d);
    if (!hexIs(d.udp, 32, "3138ab5651975bc427a5a3b43f942e09fc05be08ce4401dcf68fe05709d8ba00"))
        return "fixed K_udp";
    if (!hexIs(d.audio, 32, "473dadc888958645715a89fefea9d111d4a17c18f445cd11a1d39be74c10cb3d"))
        return "fixed K_audio";
    if (!hexIs(d.bearer, 32, "a028461cb030266e037f517db6cd458ebbce6db109bc855212a879f3b10e111f"))
        return "fixed bearer";
    if (!hexIs(d.fingerprint, 8, "630dcd2966c43366"))
        return "fixed fingerprint";
    return nullptr;
}

// §9.3 HELLO/ACK v2.
inline const char *helloAck(const DerivedKeys &d) {
    uint8_t out[56];
    HelloV2 h;
    h.caps = 0x03;
    h.port = 5004;
    h.token = 0x12345678;
    fill(h.receiverId, 0xA0, 16);
    h.counter = 6;
    encodeHelloV2(h, d.udp, out);
    if (!hexIs(out, 56, "5659484c0203138c12345678a0a1a2a3a4a5a6a7a8a9aaabacadaeaf00000006"
                        "0000000000000000a03f151c97cad8c2ea01248032e84b12"))
        return "HELLO first";
    if (!helloV2TagValid(out, d.udp))
        return "HELLO first tag";
    AckV2 a;
    a.status = AckStatus::Challenge;
    a.port = 5004;
    a.token = 0x12345678;
    a.flags = DEV_PAIRED;
    a.bootId = 0xCAFEBABE;
    a.counter = 6;
    fill(a.challenge, 1, 8);
    encodeAckV2(a, d.udp, out);
    if (!hexIs(out, 56, "56594f4b0201138c1234567800010000cafebabe0000000000000006010203040506"
                        "070800000000b346030ea42f6113d7b7e4720f026763"))
        return "ACK CHALLENGE";
    h.counter = 7;
    fill(h.challenge, 1, 8);
    encodeHelloV2(h, d.udp, out);
    if (!hexIs(out, 40, "5659484c0203138c12345678a0a1a2a3a4a5a6a7a8a9aaabacadaeaf000000070102"
                        "030405060708") ||
        !hexIs(out + 40, 16, "b291377375795d9dd51e10343c3ce56c"))
        return "HELLO counter 7";
    a = AckV2();
    a.status = AckStatus::Ok;
    a.port = 5004;
    a.token = 0x12345678;
    a.format = 2;
    a.flags = DEV_PAIRED | DEV_STREAM_REQUESTED | DEV_STREAMING;
    a.ctlSeq = 3;
    a.bootId = 0xCAFEBABE;
    a.session = 0x0BADF00D;
    a.counter = 7;
    fill(a.challenge, 1, 8);
    encodeAckV2(a, d.udp, out);
    if (!hexIs(out, 56, "56594f4b0200138c12345678020d0003cafebabe0badf00d00000007010203040506"
                        "0708000000009fbe175d62ed8a0775446e7d482a0f1e"))
        return "ACK OK";
    HelloV2 open;
    open.caps = 0x01;
    open.port = 5004;
    open.token = 0x12345678;
    open.counter = 1;
    encodeHelloV2(open, nullptr, out);
    if (!hexIs(out, 56, "5659484c0201138c1234567800000000000000000000000000000000000000010000"
                        "00000000000000000000000000000000000000000000"))
        return "open HELLO";
    return nullptr;
}

// §9.4 audio v2 packets.
inline const char *audio(const DerivedKeys &d, Workspace &w) {
    uint8_t *packet = w.packet;
    int32_t *samples = w.samples;
    memset(samples, 0, sizeof(w.samples));
    samples[0] = 1193046;
    samples[1] = -1193046;
    samples[2] = 8388607;
    samples[3] = -8388608;
    samples[4] = -1;
    samples[5] = 1;
    writeAudioHeader(packet, 2, WireFormat::S24LE, 0x0BADF00D, 42, 48000, 240, 0);
    if (!hexIs(packet, 24, "56594e4c020202180badf00d0000002a0000bb8000f00000"))
        return "S24 header";
    EncodeResult r;
    if (encodeAudioPayload(samples, 480, WireFormat::S24LE, AudioMode::Raw, 32768,
                           packet + VYNL_HEADER_SIZE, r) != 1440)
        return "S24 length";
    if (!hexIs(packet + 24, 18, "563412aacbedffff7f000080ffffff010000"))
        return "S24 payload";
    uint8_t digest[32];
    const ByteSpan whole = span(packet, 1464);
    sha256(&whole, 1, digest);
    if (!hexIs(digest, 32, "3882b7bc8a47b2f5c206e8f0792602380c41668c3920bd04e537ae2cefb3cf3f"))
        return "S24 packet sha";
    writeAudioHeader(packet, 2, WireFormat::S24LE, 0x0BADF00D, 42, 48000, 240, PKT_FLAG_TAG);
    if (!hexIs(packet, 24, "56594e4c020202180badf00d0000002a0000bb8000f00001"))
        return "tagged header";
    audioPacketTag(d.audio, packet, 1464, 0x12345678, 0xCAFEBABE, packet + 1464);
    if (!hexIs(packet + 1464, 8, "1f2d0bfadd91a174"))
        return "audio tag";
    writeAudioHeader(packet, 2, WireFormat::S16LE, 0x0BADF00D, 42, 48000, 240, 0);
    if (!hexIs(packet, 24, "56594e4c020201180badf00d0000002a0000bb8000f00000"))
        return "S16 v2 header";
    return nullptr;
}
} // namespace contract_vectors

inline const char *runContractVectors() {
    contract_vectors::Workspace *w = new (std::nothrow) contract_vectors::Workspace;
    if (!w)
        return "out of memory";
    const char *failure = contract_vectors::hkdfRfc5869();
    DerivedKeys fixed;
    if (!failure)
        failure = contract_vectors::fixedKeys(fixed);
    if (!failure)
        failure = contract_vectors::helloAck(fixed);
    if (!failure)
        failure = contract_vectors::audio(fixed, *w);
    if (!failure)
        failure = contract_vectors::pairing(*w);
    delete w;
    return failure;
}
