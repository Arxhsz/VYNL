import struct
import unittest
from vynl_receiver import HEADER, FRAMES, RATE, SILENCE, JitterBuffer, parse_packet


def packet(seq=0, session=1):
    payload = struct.pack('<hh', 1234, -2345) * FRAMES
    return HEADER.pack(b'VYNL', 1, 2, 1, HEADER.size, session, seq, RATE, FRAMES, 0) + payload


class ReceiverTests(unittest.TestCase):
    def test_default_buffer_policy_is_bounded(self):
        buf = JitterBuffer()
        self.assertEqual((buf.target, buf.max_target, buf.capacity), (60, 90, 130))

    def test_header_and_channel_order(self):
        session, seq, payload = parse_packet(packet(123, 7))
        self.assertEqual((session, seq), (7, 123))
        self.assertEqual(struct.unpack_from('<hh', payload), (1234, -2345))

    def test_invalid_packets(self):
        valid = packet()
        for offset in (0, 4, 5, 6, 7, 16, 20, 22):
            bad = bytearray(valid)
            bad[offset] ^= 0xff
            with self.assertRaises(ValueError):
                parse_packet(bad)
        for bad in (b'', valid[:-1], valid+b'\0'):
            with self.assertRaises(ValueError):
                parse_packet(bad)

    def make_buffer(self, order=range(12)):
        buf = JitterBuffer(60)
        for seq in order:
            buf.push(1, seq, bytes([seq % 255 + 1]) * 960, 1.0)
        return buf

    def test_reorders_without_loss(self):
        buf = self.make_buffer([0, 2, 1, *range(3, 12)])
        for seq in range(12):
            self.assertEqual(buf.pop(1.01), bytes([seq+1])*960)
        self.assertEqual(buf.concealed, 0)
        self.assertEqual(buf.reordered, 1)

    def test_loss_inserts_one_block_silence(self):
        buf = self.make_buffer([0, *range(2, 12)])
        buf.pop(1.01)
        concealed = buf.pop(1.02)
        self.assertEqual(len(concealed), len(SILENCE))
        self.assertNotEqual(concealed, SILENCE)
        recovered = buf.pop(1.03)
        self.assertEqual(len(recovered), len(SILENCE))
        self.assertEqual(buf.concealed, 1)

    def test_silence_concealment_stays_silent(self):
        buf = JitterBuffer(60)
        for seq in [0, *range(2, 13)]:
            buf.push(1, seq, SILENCE, 1.0)
        self.assertEqual(buf.pop(1.01), SILENCE)
        self.assertEqual(buf.pop(1.02), SILENCE)

    def test_duplicate_and_late(self):
        buf = self.make_buffer()
        self.assertFalse(buf.push(1, 1, SILENCE, 1.0))
        buf.pop(1.01)
        self.assertFalse(buf.push(1, 0, SILENCE, 1.02))
        self.assertEqual((buf.duplicates, buf.late), (1, 1))

    def test_sequence_wrap(self):
        buf = JitterBuffer(60)
        for i in range(12):
            buf.push(1, (0xfffffffc+i)&0xffffffff, bytes([i+1])*960, 1.0)
        for i in range(12):
            self.assertEqual(buf.pop(1.01), bytes([i+1])*960)
        self.assertEqual(buf.concealed, 0)

    def test_restart_rejects_old_session(self):
        buf = self.make_buffer()
        buf.push(2, 200, SILENCE, 1.1)
        self.assertEqual(len(buf.pending), 1)
        self.assertFalse(buf.push(1, 13, SILENCE, 1.2))
        self.assertFalse(buf.playing)
        self.assertEqual(buf.session_restarts, 1)

    def test_new_session_discards_old_audio(self):
        buf = self.make_buffer()
        self.assertNotEqual(buf.pop(1.01), SILENCE)
        fresh = struct.pack('<hh', 8000, -8000) * FRAMES
        for seq in range(500, 512):
            self.assertTrue(buf.push(2, seq, fresh, 1.1 + (seq - 500) * .005))
        first = buf.pop(1.2)
        self.assertEqual(first, fresh)
        self.assertTrue(all(payload == fresh for payload in buf.pending.values()))
        self.assertEqual(buf.session_restarts, 1)

    def test_idle_and_restart(self):
        buf = self.make_buffer()
        self.assertNotEqual(buf.pop(1.1), SILENCE)
        self.assertEqual(buf.pop(2), SILENCE)
        self.assertFalse(buf.playing)
        for i in range(12):
            buf.push(1, 200+i, bytes([9])*960, 2.1)
        self.assertEqual(buf.pop(2.11), bytes([9])*960)

    def test_large_gap_bounded(self):
        buf = self.make_buffer()
        buf.push(1, 1_000_000, SILENCE, 1.1)
        self.assertEqual(len(buf.pending), 1)
        self.assertEqual(buf.resyncs, 1)
        self.assertEqual(buf.overruns, 1)
        for i in range(1, 10000):
            buf.push(1, 1_000_000+i, SILENCE, 1.1)
            self.assertLessEqual(len(buf.pending), buf.capacity)

    def test_callback_never_waits_for_lock(self):
        buf = self.make_buffer()
        with buf.lock:
            self.assertEqual(buf.pop(1.1), SILENCE)
        self.assertEqual(buf.callback_misses, 1)

    def test_burst_start_trims_to_target(self):
        buf = JitterBuffer(120)
        for i in range(40):
            buf.push(1, i, bytes([i+1])*960, 1.0)
        self.assertEqual(buf.pop(1.01), bytes([1])*960)
        self.assertEqual(buf.trimmed, 0)
        self.assertEqual(buf.resyncs, 0)

    def test_prebuffer(self):
        buf = self.make_buffer(range(9))
        self.assertEqual(buf.pop(1.01), SILENCE)
        self.assertEqual(len(buf.pending), 9)

    def test_underflow_adapts_target(self):
        buf = self.make_buffer()
        initial = buf.target
        for _ in range(13):
            buf.pop(1.1)
        self.assertEqual(buf.underflows, 1)
        self.assertEqual(buf.target, initial + 4)

    def test_clock_drift_estimate(self):
        buf = JitterBuffer(60)
        for seq in range(1001):
            buf.push(1, seq, SILENCE, seq * 0.0050005)
        self.assertAlmostEqual(buf.clock_ppm, -100, delta=2)
        self.assertLess(buf.jitter_ms, 0.01)


if __name__ == '__main__':
    unittest.main()
