"""Jitter buffer v0.14: profiles, ordering edge cases, formats, drift control."""
import random
import struct
import unittest

from vynl.core.jitter_buffer import LATENCY_PROFILES, JitterBuffer
from vynl.core.protocol import FORMAT_S16, FORMAT_S24, FRAMES, MASK, SILENCE_BY_FORMAT


def ramp_block(seq):
    """S16 block whose left channel is a global frame counter (mod 2^15)."""
    return struct.pack(f"<{FRAMES * 2}h", *[v for f in range(FRAMES)
                                             for v in (((seq * FRAMES + f) % 32768), 0)])


def left_values(pcm):
    return list(struct.unpack(f"<{len(pcm) // 2}h", pcm))[0::2]


class ProfileTests(unittest.TestCase):
    def test_profiles_match_contract(self):
        expected = {"low": (30, 50, 80), "balanced": (60, 90, 130), "max": (90, 120, 180)}
        for name, (target, max_target, capacity) in expected.items():
            buf = JitterBuffer(profile=name)
            self.assertEqual((buf.target, buf.max_target, buf.capacity), (target, max_target, capacity))
        self.assertEqual(JitterBuffer().profile, "balanced")
        self.assertEqual(set(LATENCY_PROFILES), {"low", "balanced", "max"})

    def test_latency_override_keeps_capacity_above_target(self):
        buf = JitterBuffer(600)
        self.assertEqual((buf.base_target, buf.max_target), (120, 120))
        self.assertGreaterEqual(buf.capacity, buf.max_target + 30)
        buf = JitterBuffer(80, profile="low")
        self.assertEqual(buf.base_target, 16)

    def test_set_profile_resets(self):
        buf = JitterBuffer(60)
        for seq in range(20):
            buf.push(1, seq, bytes(960), 1.0)
        buf.set_profile("max")
        self.assertEqual((buf.target, buf.profile, len(buf.pending)), (90, "max", 0))
        self.assertEqual(buf.snapshot()["resets"], 1)


class OrderingTests(unittest.TestCase):
    def test_wrap_with_reorder_duplicate_and_late(self):
        buf = JitterBuffer(60)
        start = MASK - 5
        order = [start + i for i in (0, 1, 3, 2, 4, 6, 5, 7, 8, 9, 10, 11, 12)]
        for seq in order:
            self.assertTrue(buf.push(1, seq & MASK, ramp_block(seq & 0xFF), 1.0))
        self.assertFalse(buf.push(1, (start + 7) & MASK, ramp_block(0), 1.0))  # duplicate
        self.assertEqual(buf.reordered, 2)
        for i in range(13):
            self.assertEqual(buf.pop(1.0 + i * .005), ramp_block((start + i) & 0xFF))
        self.assertFalse(buf.push(1, (start + 3) & MASK, ramp_block(0), 1.1))   # late
        self.assertEqual((buf.duplicates, buf.late, buf.concealed), (1, 1, 0))

    def test_session_change_flushes_and_switches_format(self):
        buf = JitterBuffer(60)
        for seq in range(15):
            buf.push(1, seq, ramp_block(seq), 1.0)
        buf.pop(1.0)
        s24 = bytes([1, 2, 3]) * (FRAMES * 2)
        for seq in range(100, 112):
            self.assertTrue(buf.push(2, seq, s24, 1.1, FORMAT_S24))
        self.assertEqual((buf.fmt, buf.sample_width, len(buf.pending)), (FORMAT_S24, 3, 12))
        self.assertEqual(buf.pop(1.11), s24)
        # Format change without a session change is rejected.
        self.assertFalse(buf.push(2, 112, bytes(960), 1.12, FORMAT_S16))
        self.assertEqual(buf.format_rejects, 1)
        # Wrong payload length for the declared format is rejected.
        self.assertFalse(buf.push(2, 113, bytes(960), 1.12, FORMAT_S24))
        snap = buf.snapshot()
        self.assertEqual((snap["format"], snap["sample_width"]), ("s24", 3))
        # Old session stays rejected after the switch.
        self.assertFalse(buf.push(1, 50, ramp_block(1), 1.2))

    def test_reset_forget_session_rejects_stale_packets(self):
        buf = JitterBuffer(60)
        for seq in range(12):
            buf.push(7, seq, ramp_block(seq), 1.0)
        buf.reset(forget_session=True)
        self.assertFalse(buf.push(7, 12, ramp_block(12), 1.1))      # stale pre-reboot packet
        self.assertTrue(buf.push(8, 0, ramp_block(0), 1.1))

    def test_reset_keeps_session_for_sleep_wake(self):
        buf = JitterBuffer(60)
        for seq in range(12):
            buf.push(7, seq, ramp_block(seq), 1.0)
        buf.reset()
        self.assertEqual(len(buf.pending), 0)
        self.assertTrue(buf.push(7, 500, ramp_block(5), 2.0))      # same session resumes
        self.assertEqual(buf.session_restarts, 0)

    def test_long_gap_goes_silent_then_restarts(self):
        buf = JitterBuffer(60)
        for seq in range(12):
            buf.push(1, seq, ramp_block(seq), 1.0)
        self.assertNotEqual(buf.pop(1.0), SILENCE_BY_FORMAT[FORMAT_S16])
        self.assertEqual(buf.pop(1.9), SILENCE_BY_FORMAT[FORMAT_S16])
        self.assertFalse(buf.playing)
        for seq in range(5000, 5012):
            buf.push(1, seq, ramp_block(seq), 2.0)
        self.assertEqual(buf.pop(2.0), ramp_block(5000))

    def test_s24_concealment_and_fade_in(self):
        buf = JitterBuffer(60)
        loud = ((1 << 22).to_bytes(3, "little", signed=True) * 2) * FRAMES
        for seq in [0, *range(2, 13)]:
            buf.push(3, seq, loud, 1.0, FORMAT_S24)
        self.assertEqual(buf.pop(1.0), loud)
        concealed = buf.pop(1.005)
        self.assertEqual(len(concealed), 1440)
        self.assertNotEqual(concealed, SILENCE_BY_FORMAT[FORMAT_S24])
        self.assertEqual(concealed[-6:], bytes(6))       # faded to zero
        faded = buf.pop(1.01)
        self.assertEqual(faded[:6], bytes(6))            # fade-in starts at zero
        self.assertEqual(faded[-6:], loud[-6:])


class DriftTests(unittest.TestCase):
    def test_single_frame_drop_and_insert_are_averaged(self):
        for direction in (1, -1):
            buf = JitterBuffer(60)
            for seq in range(14):
                buf.push(1, seq, ramp_block(seq), 0.0)
            buf.pop(0.0)                       # start playout (block 0)
            buf.playout_start = -100.0
            buf.level_ema = (buf.target * 5) + 20 * direction
            buf.correcting = direction
            out = buf.pop(1.0) + buf.pop(1.005)
            self.assertEqual(len(out), 2 * 960)
            values = left_values(out)
            base = FRAMES  # block 1 starts at global frame 240
            if direction > 0:
                expected = list(range(base, base + 119)) + [((base + 119) + (base + 120)) >> 1] + \
                    list(range(base + 121, base + 121 + 360))
            else:
                expected = list(range(base, base + 121)) + [((base + 120) + (base + 121)) >> 1] + \
                    list(range(base + 121, base + 121 + 358))
            self.assertEqual(values, expected[:480])
            self.assertEqual((buf.drift_drops, buf.drift_inserts), (1, 0) if direction > 0 else (0, 1))

    def simulate(self, ppm, seconds=300, jitter_ms=2.0, seed=1):
        rng = random.Random(seed)
        buf = JitterBuffer()
        source_period = 0.005 / (1 + ppm / 1e6)
        t_push = 0.0
        t_pop = 0.0
        seq = 0
        levels = []
        while t_pop < seconds:
            arrival = t_push + rng.uniform(0, jitter_ms / 1000)
            if arrival <= t_pop:
                buf.push(1, seq, bytes(960), arrival)
                seq += 1
                t_push += source_period
                continue
            out = buf.pop(t_pop)
            self.assertEqual(len(out), 960)
            if t_pop > seconds - 60:
                levels.append(buf.level_ema)
            t_pop += 0.005
        return buf, levels

    def test_drift_controller_tracks_plus_minus_200ppm_without_hard_trims(self):
        for ppm in (200, -200, 100, -100):
            with self.subTest(ppm=ppm):
                buf, levels = self.simulate(ppm)
                target = buf.target * 5
                self.assertEqual(buf.hard_trims, 0)
                self.assertEqual(buf.trimmed, 0)
                self.assertEqual(buf.underflows, 0)
                self.assertLess(max(abs(level - target) for level in levels), 15.0)
                snap = buf.snapshot()
                if ppm > 0:
                    self.assertGreater(buf.drift_drops, 0)
                    self.assertEqual(buf.drift_inserts, 0)
                else:
                    self.assertGreater(buf.drift_inserts, 0)
                    self.assertEqual(buf.drift_drops, 0)
                self.assertAlmostEqual(snap["drift_ppm_est"], ppm, delta=abs(ppm) * 0.35)

    def test_no_correction_without_drift(self):
        buf, levels = self.simulate(0, seconds=120)
        self.assertEqual((buf.drift_drops, buf.drift_inserts, buf.hard_trims), (0, 0, 0))

    def test_without_controller_drift_would_need_hard_trims(self):
        buf = JitterBuffer(drift_correction=False)
        period = 0.005 / (1 + 2000 / 1e6)   # extreme 2000 ppm source
        t_push = t_pop = 0.0
        seq = 0
        while t_pop < 200:
            if t_push <= t_pop:
                buf.push(1, seq, bytes(960), t_push)
                seq += 1
                t_push += period
                continue
            buf.pop(t_pop)
            t_pop += 0.005
        self.assertGreater(buf.hard_trims, 0)   # safety net still works and is counted


if __name__ == "__main__":
    unittest.main()
