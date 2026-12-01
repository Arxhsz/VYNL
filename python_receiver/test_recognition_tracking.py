"""Pure recognition policy: arbitration, scheduling/back-off, publish cadence."""
import unittest

from vynl.recognition.shazam import parse_recognition_result
from vynl.recognition.tracking import (
    CORRECT, HOLD_JUMP, HOLD_SWITCH, KEEP, NEW_TRACK, NOW_PLAYING_KEEPALIVE, REPOSITION,
    RESTART, RecognitionScheduler, TrackArbiter, now_playing_publish_due,
    offsets_strongly_agree)

A = ("song a", "artist")
B = ("song b", "artist")


def confident_arbiter(identity=A):
    arbiter = TrackArbiter()
    arbiter.decide(identity, 30.0, 100.0)
    # Second agreeing match makes it confident.
    assert arbiter.decide(identity, 40.0, 110.0, predicted=40.2).kind == CORRECT
    return arbiter


class TrackArbiterTests(unittest.TestCase):
    def test_first_match_is_accepted_immediately(self):
        self.assertEqual(TrackArbiter().decide(A, 30.0, 100.0).kind, NEW_TRACK)

    def test_unconfirmed_track_switches_on_one_match(self):
        arbiter = TrackArbiter()
        arbiter.decide(A, 30.0, 100.0)
        self.assertEqual(arbiter.decide(B, 20.0, 108.0, predicted=38.0).kind, NEW_TRACK)

    def test_wrong_match_against_confident_track_needs_two_agreeing_matches(self):
        arbiter = confident_arbiter()
        self.assertEqual(arbiter.decide(B, 70.0, 120.0, predicted=50.0).kind, HOLD_SWITCH)
        # Back to A: the stray B is forgotten.
        self.assertEqual(arbiter.decide(A, 58.0, 128.0, predicted=58.0).kind, CORRECT)
        self.assertEqual(arbiter.decide(B, 90.0, 136.0, predicted=66.0).kind, HOLD_SWITCH)
        # Second B whose offset continues the first B's timeline: switch.
        self.assertEqual(arbiter.decide(B, 98.5, 144.0, predicted=74.0).kind, NEW_TRACK)
        self.assertEqual(arbiter.identity, B)

    def test_two_b_matches_with_inconsistent_offsets_do_not_switch(self):
        arbiter = confident_arbiter()
        self.assertEqual(arbiter.decide(B, 70.0, 120.0, predicted=50.0).kind, HOLD_SWITCH)
        self.assertEqual(arbiter.decide(B, 20.0, 128.0, predicted=58.0).kind, HOLD_SWITCH)
        self.assertEqual(arbiter.identity, A)

    def test_natural_transition_after_track_end_switches_on_one_match(self):
        arbiter = confident_arbiter()
        decision = arbiter.decide(B, 14.0, 400.0, predicted=235.0, duration=240.0)
        self.assertEqual(decision.kind, NEW_TRACK)

    def test_strong_offset_agreement_switches_on_one_match(self):
        arbiter = confident_arbiter()
        self.assertEqual(arbiter.decide(B, 70.0, 120.0, predicted=50.0, strong=True).kind,
                         NEW_TRACK)

    def test_first_match_after_silence_switches_immediately(self):
        arbiter = confident_arbiter()
        arbiter.mark_silence()
        self.assertEqual(arbiter.decide(B, 25.0, 300.0, predicted=60.0).kind, NEW_TRACK)

    def test_small_error_gives_bounded_correction(self):
        arbiter = confident_arbiter()
        decision = arbiter.decide(A, 57.0, 127.0, predicted=50.0)
        self.assertEqual(decision.kind, CORRECT)
        self.assertAlmostEqual(decision.correction, 1.5)  # capped
        decision = arbiter.decide(A, 60.0, 137.0, predicted=61.0)
        self.assertAlmostEqual(decision.correction, -.35)

    def test_forward_reposition_needs_two_consistent_matches(self):
        arbiter = confident_arbiter()
        self.assertEqual(arbiter.decide(A, 150.0, 120.0, predicted=50.0).kind, HOLD_JUMP)
        decision = arbiter.decide(A, 158.2, 128.0, predicted=58.0)
        self.assertEqual(decision.kind, REPOSITION)
        self.assertAlmostEqual(decision.position, 158.2)

    def test_backward_reposition_needs_two_consistent_matches(self):
        arbiter = confident_arbiter()
        self.assertEqual(arbiter.decide(A, 80.0, 200.0, predicted=130.0).kind, HOLD_JUMP)
        # A single outlier followed by a normal match cancels the jump.
        self.assertEqual(arbiter.decide(A, 138.0, 208.0, predicted=138.0).kind, CORRECT)
        self.assertEqual(arbiter.decide(A, 80.0, 216.0, predicted=146.0).kind, HOLD_JUMP)
        self.assertEqual(arbiter.decide(A, 88.0, 224.0, predicted=154.0).kind, REPOSITION)

    def test_inconsistent_jumps_never_reposition(self):
        arbiter = confident_arbiter()
        self.assertEqual(arbiter.decide(A, 150.0, 120.0, predicted=50.0).kind, HOLD_JUMP)
        self.assertEqual(arbiter.decide(A, 100.0, 128.0, predicted=58.0).kind, HOLD_JUMP)

    def test_repeat_after_track_end_restarts_on_one_match(self):
        arbiter = confident_arbiter()
        decision = arbiter.decide(A, 12.0, 400.0, predicted=240.0, duration=240.0)
        self.assertEqual(decision.kind, RESTART)
        self.assertEqual(decision.position, 12.0)

    def test_repeat_mid_track_needs_confirmation_then_restarts(self):
        arbiter = confident_arbiter()
        self.assertEqual(arbiter.decide(A, 12.0, 200.0, predicted=130.0,
                                        duration=240.0).kind, HOLD_JUMP)
        self.assertEqual(arbiter.decide(A, 20.0, 208.0, predicted=138.0,
                                        duration=240.0).kind, RESTART)

    def test_match_without_offset_keeps_clock(self):
        arbiter = confident_arbiter()
        self.assertEqual(arbiter.decide(A, None, 120.0, predicted=50.0).kind, KEEP)

    def test_offsets_strongly_agree(self):
        self.assertTrue(offsets_strongly_agree([82.25, 82.3]))
        self.assertFalse(offsets_strongly_agree([82.25]))
        self.assertFalse(offsets_strongly_agree([82.25, 90.0]))

    def test_parse_result_exposes_all_offsets(self):
        result = parse_recognition_result({
            "matches": [{"offset": 1.0}, {"offset": 1.1}],
            "track": {"title": "T", "subtitle": "A"}})
        self.assertEqual(result["offsets"], (1.0, 1.1))


class RecognitionSchedulerTests(unittest.TestCase):
    def test_first_attempt_waits_for_a_full_window_then_follows_cadence(self):
        scheduler = RecognitionScheduler(8, 10, now=0.0)
        self.assertFalse(scheduler.due(9.9))
        self.assertTrue(scheduler.due(10.0))
        scheduler.started(10.0)
        scheduler.succeeded(13.0)
        self.assertFalse(scheduler.due(17.9))
        self.assertTrue(scheduler.due(18.0))

    def test_cadence_setting_change_is_honored(self):
        scheduler = RecognitionScheduler(8, 0, now=0.0)
        scheduler.interval = 6.0
        scheduler.started(0.0)
        scheduler.succeeded(1.0)
        self.assertTrue(scheduler.due(6.0))

    def test_no_overlapping_requests_even_when_forced(self):
        scheduler = RecognitionScheduler(8, 0, now=0.0)
        scheduler.started(0.0)
        self.assertFalse(scheduler.due(100.0))
        self.assertFalse(scheduler.due(100.0, force=True))

    def test_failures_back_off_exponentially_with_cap(self):
        scheduler = RecognitionScheduler(8, 0, now=0.0)
        delays = []
        now = 0.0
        for _ in range(6):
            scheduler.started(now)
            delays.append(scheduler.failed(now))
            now = scheduler.next_attempt
        self.assertEqual(delays, [16, 32, 64, 120, 120, 120])
        self.assertTrue(scheduler.backing_off(now - 1))
        scheduler.started(now)
        scheduler.succeeded(now)
        self.assertEqual(scheduler.failures, 0)
        self.assertTrue(scheduler.due(now + 8))

    def test_defer_does_not_shorten_backoff(self):
        scheduler = RecognitionScheduler(8, 0, now=0.0)
        scheduler.started(0.0)
        scheduler.failed(0.0)
        scheduler.defer(1.0, 2)
        self.assertFalse(scheduler.due(10.0))

    def test_manual_identify_bypasses_backoff_with_spacing(self):
        scheduler = RecognitionScheduler(8, 0, now=0.0)
        scheduler.started(0.0)
        scheduler.failed(0.5)
        self.assertFalse(scheduler.due(1.0, force=True))
        self.assertTrue(scheduler.due(2.5, force=True))


class NowPlayingCadenceTests(unittest.TestCase):
    def test_publish_cadence_follows_contract(self):
        identity = (A, 240)
        self.assertTrue(now_playing_publish_due(None, identity, True, 10.0, 0.0))
        last = (identity, True, 10.0, 0.0)
        self.assertFalse(now_playing_publish_due(last, identity, True, 15.0, 5.0))
        self.assertTrue(now_playing_publish_due(last, identity, True, 17.0, 5.0))  # drift
        self.assertTrue(now_playing_publish_due(last, identity, False, 15.0, 5.0))  # pause
        self.assertTrue(now_playing_publish_due(last, (B, 200), True, 15.0, 5.0))
        self.assertTrue(now_playing_publish_due(
            last, identity, True, 10.0 + NOW_PLAYING_KEEPALIVE, NOW_PLAYING_KEEPALIVE))
        paused = (identity, False, 10.0, 0.0)
        self.assertFalse(now_playing_publish_due(paused, identity, False, 10.0, 5.0))


if __name__ == "__main__":
    unittest.main()
