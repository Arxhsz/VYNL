"""Contract §9 test vectors and wire-format parse/reject tests."""
import hashlib
import struct
import unittest

from vynl.core import crypto
from vynl.core.protocol import (ACK_CHALLENGE, ACK_OK, CAP_AUDIO_TAG, CAP_S24, FORMAT_S16,
                                FORMAT_S24, HEADER, V2_SIZE, audio_tag, encode_ack_v2,
                                encode_audio, encode_hello_v1, encode_hello_v2, is_ack_v1,
                                parse_ack_v2, parse_audio, parse_hello_v2, parse_packet,
                                s16_to_s24, s24_to_s16)

H = bytes.fromhex
DEVICE_ID = bytes(range(0x10, 0x20))
RECEIVER_ID = bytes(range(0xA0, 0xB0))
X_R = int("9ce4ebc92396fd087da304cdaa8505fe4d31356bcaf2e42131a56b4cca482074", 16)
X_D = int("a55fb6a8cfd1e78d10fc26cbbfb83e4319363aa2b6f3d71833cbef485f049a09", 16)
NR = bytes(range(0x20, 0x30))
ND = bytes(range(0x30, 0x40))
Y_R_HEX = (
    "18cab659e7f922986ad2b52b001199dea6fcca3d70426be93a03c8185a88078c"
    "defac2c54eec76176a879fdff83600718cb719d885d494dae461dad0610fac1a"
    "22fb45d8ad6973837fb68b51e5c8ff6449ca4d3448f10a42776bf5fa9760c5ee"
    "38d836687490279bf213b7913ecdc4bdfd768b6252469d0cba041975b054d124"
    "03f2ac6caf4023b5d421ef53001c922b8a222bf71793a5893d9c38e5e7d6e86d"
    "496e0d76a3b738690384d485702b3918cc2e183414e07cdb476453b2c978ac4e"
    "3dec5739c2cb985aafcf43be91d1ec8148a76ab08995d8162515701683028ed9"
    "cf7f5a4dcb5a5c8bd0f1cfac023eecc55a96d2750fb8f4e227b4dda0f7a0bfdc")
Y_D_HEX = (
    "1088000e051d1b4a167983fe2530cbe479dd8c6e8be9ba61eac48088a5131cbe"
    "daf679fd62dab52b5f3fb597b142f45e8815d7bb6746f2c8be2f97aea52614e3"
    "29e3ac3ed927b3289fcb71c0fddf486fac7348d4a3b2e984734d4aa311e9c03a"
    "dcd8b3c9368dce8ffeb12f34b5669d60678a51639e296035f726e4d8aef194d9"
    "2ef0f8bcab967ab0e1f3325313b3b9539977b59881c8297fde04abbc7016670b"
    "e25719cab5f943b91c616fb93cd229224da63855f052b45d39c48752416d701a"
    "473b5dc0e32db0be992c6914dfb2d9501bb30e2369b38c7d9fb59917fa054ada"
    "a5b9085b1c440994ab77221e91393a222ae543d8f0c994d1e4a8bb800d3d64ca")
K0 = bytes(range(32))
K0_UDP = crypto.derive_udp_key(K0)
K0_AUDIO = crypto.derive_audio_key(K0)


def s24(v):
    return (v & 0xFFFFFF).to_bytes(3, "little")


def vector_s24_payload():
    frames = [(0x123456, -0x123456), (8388607, -8388608), (-1, 1)] + [(0, 0)] * 237
    return b"".join(s24(left) + s24(right) for left, right in frames)


class PrimitiveTests(unittest.TestCase):
    def test_hkdf_rfc5869_case1(self):
        okm = crypto.hkdf_sha256(H("0b" * 22), H("000102030405060708090a0b0c"),
                                 H("f0f1f2f3f4f5f6f7f8f9"), 42)
        self.assertEqual(okm.hex(), "3cb25f25faacd57a90434f64d0362f2a2d2d0a90cf1a5a4c5db02d56"
                                    "ecc4c5bf34007208d5b887185865")

    def test_dh_public_range_check(self):
        for bad in (0, 1, crypto.DH_P - 1, crypto.DH_P, crypto.DH_P + 5, -3):
            self.assertFalse(crypto.dh_check_public(bad))
            with self.assertRaises(ValueError):
                crypto.dh_shared(bad, X_R)
        self.assertTrue(crypto.dh_check_public(2))


class PairingVectorTests(unittest.TestCase):
    """§9.1"""

    def test_x_values_are_sha256_of_labels(self):
        self.assertEqual(int.from_bytes(crypto.sha256(b"vynl test receiver private"), "big"), X_R)
        self.assertEqual(int.from_bytes(crypto.sha256(b"vynl test device private"), "big"), X_D)

    def test_full_pairing_vector(self):
        y_r, y_d = crypto.dh_public(X_R), crypto.dh_public(X_D)
        self.assertEqual(crypto.int_to_bytes(y_r).hex(), Y_R_HEX)
        self.assertEqual(crypto.int_to_bytes(y_d).hex(), Y_D_HEX)
        z = crypto.dh_shared(y_d, X_R)
        self.assertEqual(z, crypto.dh_shared(y_r, X_D))
        self.assertEqual(crypto.sha256(z).hex(),
                         "ebdeb30eb73e6dd40aff11b969c8a82c307db2a90017c18a5084857408071b07")
        self.assertEqual(crypto.pair_commit(ND, y_d, y_r).hex(),
                         "0802c295f7c6abe6e1e9f8954786a04de31bb2fdc13752a035d001facea785b9")
        th = crypto.pair_transcript(DEVICE_ID, RECEIVER_ID, y_r, y_d, NR, ND)
        self.assertEqual(th.hex(), "b96995e8afb7a65c9e056f55a726171a3f2ddd8927e96968c6d35777310dc163")
        self.assertEqual(crypto.pair_sas(th), 587673)
        k = crypto.pair_key(z, NR, ND, th)
        self.assertEqual(k.hex(), "9d981a2ea6d23bfa7e4da2292d2560cd0d71068b34f5c6c22eea858dca38bde5")
        self.assertEqual(crypto.confirm_receiver(k, th).hex(),
                         "6947c9780d7f214efb6d75a59ad9d4cc05a4595812d9bccc7aee05a5c0b04300")
        self.assertEqual(crypto.confirm_device(k, th).hex(),
                         "c8e745cfc912d9ab9718949dd9ad2e97050fe99c733b7e0effaf1c4d4f1d9210")
        self.assertEqual(crypto.derive_udp_key(k).hex(),
                         "f7187c68bdf0707b387f4109ce01216956ccc1b04b96494dad94dc9ebc58b740")
        self.assertEqual(crypto.derive_audio_key(k).hex(),
                         "fc56c3ba729b3a4ed7bea2cd6d96f979695729b94896918c1608ad1cfa1e4395")
        self.assertEqual(crypto.derive_bearer(k),
                         "6a8628f06ed40524e66bf1d6f01752de84f802d69f429851d76a4f8343520776")
        self.assertEqual(crypto.fingerprint(k), "68e701848646ecb4")

    def test_fixed_key_subkeys(self):
        """§9.2"""
        self.assertEqual(K0_UDP.hex(), "3138ab5651975bc427a5a3b43f942e09fc05be08ce4401dcf68fe05709d8ba00")
        self.assertEqual(K0_AUDIO.hex(), "473dadc888958645715a89fefea9d111d4a17c18f445cd11a1d39be74c10cb3d")
        self.assertEqual(crypto.derive_bearer(K0),
                         "a028461cb030266e037f517db6cd458ebbce6db109bc855212a879f3b10e111f")
        self.assertEqual(crypto.fingerprint(K0), "630dcd2966c43366")


class HelloAckVectorTests(unittest.TestCase):
    """§9.3"""
    CHAL = H("0102030405060708")

    def test_first_hello_counter6(self):
        hello = encode_hello_v2(0x03, 5004, 0x12345678, 6, RECEIVER_ID, bytes(8), K0_UDP)
        self.assertEqual(hello.hex(), "5659484c0203138c12345678a0a1a2a3a4a5a6a7a8a9aaabacadaeaf"
                                      "000000060000000000000000a03f151c97cad8c2ea01248032e84b12")
        parsed = parse_hello_v2(hello, K0_UDP)
        self.assertTrue(parsed["tag_valid"])
        self.assertEqual(parsed["caps"], CAP_S24 | CAP_AUDIO_TAG)

    def test_challenge_ack(self):
        ack = encode_ack_v2(ACK_CHALLENGE, 5004, 0x12345678, 0, 0x01, 0, 0xCAFEBABE, 0, 6,
                            self.CHAL, K0_UDP)
        self.assertEqual(ack.hex(), "56594f4b0201138c1234567800010000cafebabe00000000000000060102"
                                    "03040506070800000000b346030ea42f6113d7b7e4720f026763")
        parsed = parse_ack_v2(ack, K0_UDP)
        self.assertTrue(parsed.tag_valid)
        self.assertEqual((parsed.status, parsed.counter, parsed.challenge), (ACK_CHALLENGE, 6, self.CHAL))

    def test_second_hello_counter7(self):
        hello = encode_hello_v2(0x03, 5004, 0x12345678, 7, RECEIVER_ID, self.CHAL, K0_UDP)
        self.assertEqual(hello[:40].hex(), "5659484c0203138c12345678a0a1a2a3a4a5a6a7a8a9aaabacadaeaf"
                                           "000000070102030405060708")
        self.assertEqual(hello[40:].hex(), "b291377375795d9dd51e10343c3ce56c")

    def test_ok_ack(self):
        ack = encode_ack_v2(ACK_OK, 5004, 0x12345678, 2, 0x0D, 3, 0xCAFEBABE, 0x0BADF00D, 7,
                            self.CHAL, K0_UDP)
        self.assertEqual(ack.hex(), "56594f4b0200138c12345678020d0003cafebabe0badf00d000000070102"
                                    "030405060708000000009fbe175d62ed8a0775446e7d482a0f1e")
        parsed = parse_ack_v2(ack, K0_UDP)
        self.assertTrue(parsed.tag_valid)
        self.assertEqual((parsed.format, parsed.flags, parsed.ctl_seq, parsed.boot_id, parsed.session),
                         (FORMAT_S24, 0x0D, 3, 0xCAFEBABE, 0x0BADF00D))
        # Wrong key or a single flipped bit fails verification.
        self.assertFalse(parse_ack_v2(ack, crypto.derive_udp_key(bytes(32))).tag_valid)
        flipped = bytearray(ack)
        flipped[13] ^= 0x02
        self.assertFalse(parse_ack_v2(bytes(flipped), K0_UDP).tag_valid)

    def test_open_hello(self):
        hello = encode_hello_v2(0x01, 5004, 0x12345678, 1)
        self.assertEqual(hello.hex(), "5659484c0201138c12345678" + "00" * 16 + "00000001" + "00" * 24)
        self.assertEqual(len(hello), V2_SIZE)

    def test_hello_rejects_bad_port_and_masks_unknown_caps(self):
        with self.assertRaises(ValueError):
            encode_hello_v2(0, 80, 1, 1)
        with self.assertRaises(ValueError):
            encode_hello_v2(0, 5004, 1, 1, RECEIVER_ID)  # authenticated without key
        self.assertEqual(encode_hello_v2(0xFF, 5004, 1, 1)[5], 0x07)

    def test_v1_hello_ack(self):
        self.assertEqual(encode_hello_v1(5004, 0x12345678).hex(), "5659484c0100138c12345678")
        ack = H("56594f4b0100138c12345678")
        self.assertTrue(is_ack_v1(ack, 5004, 0x12345678))
        self.assertFalse(is_ack_v1(ack, 5005, 0x12345678))
        self.assertFalse(is_ack_v1(ack[:-1], 5004, 0x12345678))

    def test_ack_parse_rejects(self):
        good = encode_ack_v2(ACK_OK, 5004, 1, 1, 0, 0, 1, 1, 1)
        for bad in (good[:-1], good + b"\0", b""):
            with self.assertRaises(ValueError):
                parse_ack_v2(bad)
        for offset, value in ((0, 0x00), (4, 1), (4, 3), (5, 4), (12, 3)):
            mutated = bytearray(good)
            mutated[offset] = value
            with self.assertRaises(ValueError):
                parse_ack_v2(bytes(mutated))
        self.assertFalse(parse_ack_v2(good).tagged)
        self.assertFalse(parse_ack_v2(good, K0_UDP).tag_valid)


class AudioVectorTests(unittest.TestCase):
    """§9.4"""

    def test_s24_untagged_packet(self):
        payload = vector_s24_payload()
        self.assertEqual(payload[:18].hex(), "563412aacbedffff7f000080ffffff010000")
        packet = encode_audio(2, 0x0BADF00D, 42, payload, FORMAT_S24)
        self.assertEqual(packet[:24].hex(), "56594e4c020202180badf00d0000002a0000bb8000f00000")
        self.assertEqual(len(packet), 1464)
        self.assertEqual(hashlib.sha256(packet).hexdigest(),
                         "3882b7bc8a47b2f5c206e8f0792602380c41668c3920bd04e537ae2cefb3cf3f")
        parsed = parse_audio(packet, 2, FORMAT_S24)
        self.assertEqual((parsed.session, parsed.seq, parsed.format, parsed.payload),
                         (0x0BADF00D, 42, FORMAT_S24, payload))

    def test_s24_tagged_packet(self):
        payload = vector_s24_payload()
        packet = encode_audio(2, 0x0BADF00D, 42, payload, FORMAT_S24, K0_AUDIO, 0x12345678, 0xCAFEBABE)
        self.assertEqual(packet[:24].hex(), "56594e4c020202180badf00d0000002a0000bb8000f00001")
        self.assertEqual(packet[-8:].hex(), "1f2d0bfadd91a174")
        self.assertEqual(len(packet), 1472)
        parsed = parse_audio(packet, 2, FORMAT_S24, True, K0_AUDIO, 0x12345678, 0xCAFEBABE)
        self.assertTrue(parsed.tagged)
        # Wrong instance token / boot id (replay across restarts) and wrong key fail.
        for args in ((K0_AUDIO, 0x12345679, 0xCAFEBABE), (K0_AUDIO, 0x12345678, 0xCAFEBABF),
                     (K0_UDP, 0x12345678, 0xCAFEBABE), (None, 0x12345678, 0xCAFEBABE)):
            with self.assertRaises(ValueError):
                parse_audio(packet, 2, FORMAT_S24, True, *args)
        tampered = bytearray(packet)
        tampered[30] ^= 1
        with self.assertRaises(ValueError):
            parse_audio(bytes(tampered), 2, FORMAT_S24, True, K0_AUDIO, 0x12345678, 0xCAFEBABE)
        self.assertEqual(audio_tag(K0_AUDIO, packet[:24], payload, 0x12345678, 0xCAFEBABE).hex(),
                         "1f2d0bfadd91a174")

    def test_s16_v2_header(self):
        packet = encode_audio(2, 0x0BADF00D, 42, bytes(960), FORMAT_S16)
        self.assertEqual(packet[:24].hex(), "56594e4c020201180badf00d0000002a0000bb8000f00000")
        self.assertEqual(len(packet), 984)
        self.assertEqual(len(encode_audio(2, 1, 1, bytes(960), FORMAT_S16, K0_AUDIO, 1, 1)), 992)

    def test_audio_rejects_lease_mismatch(self):
        s16 = encode_audio(2, 1, 5, bytes(960), FORMAT_S16)
        s24 = encode_audio(2, 1, 5, bytes(1440), FORMAT_S24)
        tagged = encode_audio(2, 1, 5, bytes(960), FORMAT_S16, K0_AUDIO, 1, 1)
        v1 = encode_audio(1, 1, 5, bytes(960), FORMAT_S16)
        cases = [
            (s16, (2, FORMAT_S24)),        # format not granted
            (s24, (2, FORMAT_S16)),
            (s16, (2, FORMAT_S16, True, K0_AUDIO, 1, 1)),   # tag granted but missing
            (tagged, (2, FORMAT_S16)),     # tag present but not granted
            (v1, (2, FORMAT_S16)),         # version mismatch with lease
            (s16, (1, FORMAT_S16)),
            (s16[:-1], (2, FORMAT_S16)),
            (s16 + b"\0", (2, FORMAT_S16)),
            (s16, (2, None)),              # nothing granted yet
        ]
        for data, args in cases:
            with self.assertRaises(ValueError, msg=str(args)):
                parse_audio(data, *args)
        for offset in (0, 4, 5, 6, 7, 16, 20, 22, 23):
            bad = bytearray(s16)
            bad[offset] ^= 0xFF
            with self.assertRaises(ValueError):
                parse_audio(bytes(bad), 2, FORMAT_S16)

    def test_v1_parse_unchanged(self):
        packet = encode_audio(1, 7, 123, bytes(960), FORMAT_S16)
        self.assertEqual(parse_packet(packet)[:2], (7, 123))
        self.assertEqual(parse_audio(packet, 1).seq, 123)
        with self.assertRaises(ValueError):
            parse_packet(encode_audio(2, 7, 123, bytes(960), FORMAT_S16))

    def test_s24_to_s16_rounding_and_saturation(self):
        samples = [0, 255, 128, 127, -128, -129, -127, -384, 384, -256, 8388607, -8388608, 0x123456, -0x123456, 32767 * 256 + 200]
        payload = b"".join(s24(v) for v in samples)
        out = struct.unpack(f"<{len(samples)}h", s24_to_s16(payload))
        expected = [max(-32768, min(32767, (v + 128) // 256 if v >= 0 else -((-v + 128) // 256))) for v in samples]
        self.assertEqual(list(out), expected)
        self.assertEqual(s24_to_s16(vector_s24_payload())[:4], struct.pack("<hh", 0x1234, -0x1234))

    def test_s16_to_s24_exact(self):
        pcm = struct.pack("<4h", 1, -1, 32767, -32768)
        self.assertEqual(s16_to_s24(pcm), b"".join(s24(v << 8) for v in (1, -1, 32767, -32768)))
        self.assertEqual(s24_to_s16(s16_to_s24(pcm)), pcm)


if __name__ == "__main__":
    unittest.main()
