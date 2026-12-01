"""Audio engine gain/clip guard, S24 conversion, callback routing, settings migration."""
import json
import os
import struct
import tempfile
import threading
import unittest

from vynl.core.audio_engine import (OUTPUT_CEILING, AudioEngineMixin, s24_to_s16)
from vynl.settings import (DEFAULT_SETTINGS, GAIN_STEPS_DB, load_app_settings, next_gain_db,
                           normalize_gain_db, save_app_settings)


def block(left, right=None):
    right = left if right is None else right
    return struct.pack("<hh", left, right) * 240


def peak(pcm):
    return max(abs(v) for v in struct.unpack(f"<{len(pcm) // 2}h", pcm))


class Engine(AudioEngineMixin):
    def __init__(self, gain_db=0.0):
        self.set_output_gain_db(gain_db)
        self.limiter_gain = self.output_gain


class GainTests(unittest.TestCase):
    def test_steps_and_cycle(self):
        self.assertEqual(GAIN_STEPS_DB, (-6.0, -3.0, 0.0, 3.0, 6.0))
        sequence = [0.0]
        for _ in range(5):
            sequence.append(next_gain_db(sequence[-1]))
        self.assertEqual(sequence, [0.0, 3.0, 6.0, -3.0, -6.0, 0.0])
        self.assertEqual(next_gain_db(9.0), -3.0)  # +9 is treated as +6
        with self.assertRaises(ValueError):
            Engine().set_output_gain_db(4)

    def test_unity_is_bit_exact_and_never_limits(self):
        engine = Engine(0.0)
        loud = block(32767, -32768)
        self.assertIs(engine._apply_output_gain(loud), loud)
        snap = engine.output_diagnostics_snapshot()
        self.assertFalse(snap["limiter_enabled"])
        self.assertEqual(snap["limiter_engagements"], 0)
        self.assertEqual(snap["out_clip_samples"], 480)  # full-scale samples are counted
        self.assertEqual(snap["output_peak_dbfs"], 0.0)

    def test_attenuation_has_no_limiter(self):
        engine = Engine(-6.0)
        out = engine._apply_output_gain(block(20000))
        self.assertAlmostEqual(peak(out), 20000 * 10 ** (-6 / 20), delta=2)
        self.assertEqual(engine.output_diagnostics_snapshot()["limiter_blocks"], 0)

    def test_boost_guard_engages_once_and_counts(self):
        engine = Engine(6.0)
        quiet = engine._apply_output_gain(block(1000))
        self.assertAlmostEqual(peak(quiet), 1000 * 10 ** (6 / 20), delta=2)
        for _ in range(50):
            out = engine._apply_output_gain(block(30000))
            self.assertLessEqual(peak(out), OUTPUT_CEILING)
        snap = engine.output_diagnostics_snapshot()
        self.assertEqual(snap["limiter_engagements"], 1)
        self.assertEqual(snap["limiter_blocks"], 50)
        self.assertLess(snap["gain_reduction_db"], -5.0)
        self.assertLess(snap["window_max_gain_reduction_db"], -5.0)
        self.assertEqual(snap["out_clip_samples"], 0)
        self.assertEqual(snap["input_peak"], 30000)
        self.assertLessEqual(snap["output_peak"], OUTPUT_CEILING)
        # Release (~1 s time constant): back near full gain after 5 s of quiet input.
        for _ in range(1000):
            engine._apply_output_gain(block(1000))
        self.assertGreater(engine.limiter_gain, engine.output_gain * .98)
        self.assertEqual(engine.output_diagnostics_snapshot()["window_clip_samples"], 0)
        self.assertEqual(engine.limiter_engagements, 1)


class S24Tests(unittest.TestCase):
    @staticmethod
    def reference(value):
        # Firmware pcm16Unity: round half away from zero.
        value = (value + 128) // 256 if value >= 0 else -((-value + 128) // 256)
        return max(-32768, min(32767, value))

    def check(self, values):
        pcm = b"".join((v & 0xFFFFFF).to_bytes(3, "little") for v in values)
        out = struct.unpack(f"<{len(values)}h", s24_to_s16(pcm))
        self.assertEqual(list(out), [self.reference(v) for v in values])

    def test_round_to_nearest_and_saturation(self):
        self.check([0, 127, 128, -128, -129, 255, 256, -8388608, 0x7FFF7F, -1, 1000, -1000] * 40)
        self.check([-128, -384, -127, -383, 384, -32896, 128, -8388480] * 60)
        self.check([0x7FFFFF, 0x7FFF80, 0x7FFF7F, -8388608, -8388480, -128, 12345] * 96)


class FakeJitter:
    def __init__(self, pcm):
        self.pcm = pcm

    def pop(self, _now):
        return self.pcm


class FakeStream:
    def __init__(self):
        self.published = []

    def publish(self, pcm):
        self.published.append(pcm)


class CallbackTests(unittest.TestCase):
    def make(self, pcm, gain_db=0.0):
        engine = Engine(gain_db)
        engine.jitter = FakeJitter(pcm)
        engine.pcm_stream = FakeStream()
        engine.samples = []
        engine.samples_lock = threading.Lock()
        engine.sample_blocks = 0
        engine.censor_mode = False
        engine.censor_intervals = ()
        engine.match_started_at = None
        engine.audio_paused_at = None
        engine.capture_has_audio = True
        engine.last_audio_signal = 0.0
        engine.messages = []
        engine.messages_put = None
        return engine

    def run_callback(self, engine):
        out = bytearray(960)
        engine.messages = type("Q", (), {"put": lambda *_a: None})()
        engine.callback(out, 240, None, None)
        return bytes(out)

    def test_s24_block_plays_as_s16_everywhere(self):
        values = [256 * 1000, -256 * 1000] * 240
        pcm24 = b"".join((v & 0xFFFFFF).to_bytes(3, "little") for v in values)
        engine = self.make(pcm24)
        out = self.run_callback(engine)
        self.assertEqual(out, block(1000, -1000))
        self.assertEqual(engine.pcm_stream.published, [out])
        self.assertEqual(engine.samples, [out])
        self.assertEqual(engine.s24_blocks, 1)

    def test_censorship_identical_on_mac_and_cast_recognition_untouched(self):
        pcm = block(1400, -900)
        engine = self.make(pcm, gain_db=3.0)
        engine.censor_mode = True
        engine.censor_intervals = ((0.0, 99.0),)
        engine.match_started_at = 0.0
        engine._playout_track_position = lambda _now: 10.0
        out = self.run_callback(engine)
        self.assertEqual(out, bytes(960))
        self.assertEqual(engine.pcm_stream.published, [out])
        self.assertEqual(engine.samples, [pcm])

    def test_muted_mac_still_feeds_cast(self):
        pcm = block(1400, -900)
        engine = self.make(pcm)
        engine.local_output_muted = True
        out = self.run_callback(engine)
        self.assertEqual(out, bytes(960))
        self.assertEqual(engine.pcm_stream.published, [pcm])


class SettingsTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.path = os.path.join(self.folder.name, "settings.json")

    def write(self, data):
        with open(self.path, "w", encoding="utf-8") as handle:
            json.dump(data, handle)

    def test_defaults_include_contract_keys(self):
        settings = load_app_settings(self.path)
        self.assertEqual(settings, DEFAULT_SETTINGS)
        self.assertEqual(settings["output_gain_db"], 0.0)
        self.assertEqual(settings["latency_profile"], "balanced")
        self.assertIs(settings["s24_enabled"], False)

    def test_gain_migration(self):
        for stored, expected in ((9, 6.0), (9.0, 6.0), (6, 6.0), (-6, -6.0), (3.0, 3.0),
                                 (True, 0.0), (False, 0.0), (1, 0.0), ("6", 0.0), (float("nan"), 0.0)):
            self.write({"output_gain_db": stored})
            self.assertEqual(load_app_settings(self.path)["output_gain_db"], expected, stored)
        self.assertIsNone(normalize_gain_db(12))

    def test_new_keys_are_validated(self):
        self.write({"latency_profile": "max", "s24_enabled": True})
        settings = load_app_settings(self.path)
        self.assertEqual((settings["latency_profile"], settings["s24_enabled"]), ("max", True))
        self.write({"latency_profile": "turbo", "s24_enabled": 1, "recognition_interval": True})
        settings = load_app_settings(self.path)
        self.assertEqual((settings["latency_profile"], settings["s24_enabled"],
                          settings["recognition_interval"]), ("balanced", False, 8))

    def test_atomic_save_validates_and_keeps_unknown_keys(self):
        save_app_settings({"output_gain_db": 9.0, "latency_profile": "low",
                           "future_key": {"x": 1}}, self.path)
        with open(self.path, encoding="utf-8") as handle:
            stored = json.load(handle)
        self.assertEqual(stored["output_gain_db"], 6.0)
        self.assertEqual(stored["future_key"], {"x": 1})
        self.assertEqual(os.listdir(self.folder.name), ["settings.json"])
        self.assertEqual(os.stat(self.path).st_mode & 0o777, 0o600)
        with open(self.path, "w", encoding="utf-8") as handle:
            handle.write("{corrupt")
        self.assertEqual(load_app_settings(self.path), DEFAULT_SETTINGS)


if __name__ == "__main__":
    unittest.main()
