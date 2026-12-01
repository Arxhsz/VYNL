"""Tk-thread responsiveness: hanging network, stale-result rejection, workers."""
import collections
import queue
import threading
import time
import unittest
from unittest import mock

from vynl.integrations.spotify import SpotifyResult
from vynl.recognition.shazam import RECOGNITION_BLOCKS
from vynl.recognition.tracking import TrackArbiter
from vynl.ui.app import VynlGui
from vynl.ui.background import BackgroundTasks
from vynl.ui.lyrics_page import render_gradient_field

FAST = .1  # seconds a Tk-thread handler may take with the network hung


def make_gui():
    gui = VynlGui.__new__(VynlGui)
    gui._init_recognition_state()
    gui.hero = mock.Mock()
    gui.root = mock.Mock()
    gui.status = gui.title = gui.artist = gui.lyrics = object()
    gui.spotify_sync = False
    gui.peer_ip = "192.0.2.10"
    gui._layout_hero = mock.Mock()
    gui._apply_speaker_theme = mock.Mock()
    gui.lyrics_palette = ("#000000", "#111111", "#222222")
    gui.settings = {}
    gui.auto_identify = True
    gui.output_gain_db = 0.0
    gui.recognition_interval = 8
    gui.censor_mode = True
    return gui


def match(title, position=30.0, observed_at=None, artwork="", **extra):
    value = {"title": title, "artist": "Artist", "artwork": artwork, "lyrics": [],
             "duration": 200.0, "position": position,
             "observed_at": observed_at if observed_at is not None else time.monotonic()}
    value.update(extra)
    return value


def drain_until(gui, predicate, timeout=2.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        gui.tasks.drain()
        if predicate():
            return True
        time.sleep(.01)
    return False


def hanging_urlopen(*_args, **_kwargs):
    time.sleep(1.5)
    raise OSError("network unplugged")


class HangingNetworkTests(unittest.TestCase):
    def test_tk_handlers_return_fast_while_every_request_hangs(self):
        gui = make_gui()
        with mock.patch("urllib.request.urlopen", side_effect=hanging_urlopen), \
             mock.patch("vynl.ui.settings_page.save_app_settings",
                        side_effect=lambda *_: time.sleep(1.5)):
            gui.spotify_sync = True
            gui.spotify = mock.Mock()
            gui.spotify.sync_match.side_effect = lambda *_: (
                time.sleep(1.5), SpotifyResult.failure("slow", skipped=True))[1]
            started = time.monotonic()
            gui.show_match(match("Hang Song", artwork="https://example.invalid/a.jpg",
                                 duration=None))
            self.assertLess(time.monotonic() - started, FAST)

            started = time.monotonic()
            self.assertTrue(gui.publish_now_playing(force=True))
            for _ in range(20):  # periodic poll calls never spawn threads
                gui.publish_now_playing()
            gui._save_settings()
            gui.tasks.drain()
            self.assertLess(time.monotonic() - started, FAST)
        self.assertEqual(gui.last_match, ("Hang Song", "Artist"))
        self.assertTrue(gui.enrichment_pending)

    def test_recognition_failure_backs_off_without_touching_tk(self):
        gui = make_gui()
        gui.stop = threading.Event()
        gui.identify = threading.Event()
        gui.identify.set()
        gui.capture_has_audio = True
        gui.samples = collections.deque([bytes(8)] * RECOGNITION_BLOCKS,
                                        maxlen=RECOGNITION_BLOCKS)
        gui.samples_lock = threading.Lock()
        gui.sample_blocks = RECOGNITION_BLOCKS
        gui.last_recognition_block = 0
        calls = []

        def failing(pcm):
            calls.append(len(pcm))
            gui.stop.set()
            raise TimeoutError("shazam timed out")

        gui._recognize_once = failing
        worker = threading.Thread(target=gui.recognition_loop, daemon=True)
        worker.start()
        worker.join(3)
        self.assertFalse(worker.is_alive())
        self.assertEqual(calls, [8 * RECOGNITION_BLOCKS])
        kind, text = gui.messages.get_nowait()
        self.assertEqual(kind, "status")
        self.assertIn("retrying in 16s", text)
        gui.hero.itemconfigure.assert_not_called()


class StaleResultTests(unittest.TestCase):
    def test_slow_lyrics_for_previous_track_are_discarded(self):
        gui = make_gui()
        release_a = threading.Event()

        def fake_enrich(title, *_args):
            if title == "Song A":
                release_a.wait(2)
            return {"duration": 111.0 if title == "Song A" else 222.0,
                    "lyrics_data": {"provider": title, "timed": [(1.0, title)],
                                    "censor": {"intervals": ((1.0, 2.0),), "mode": "estimated"}}}

        with mock.patch("vynl.ui.app.enrich_track", side_effect=fake_enrich):
            gui.show_match(match("Song A", duration=None))
            gui.show_match(match("Song B", duration=None))  # A was not yet confident
            self.assertEqual(gui.last_match[0], "Song B")
            self.assertTrue(drain_until(gui, lambda: gui.lyrics_data is not None))
            self.assertEqual(gui.lyrics_data["provider"], "Song B")
            release_a.set()
            self.assertTrue(drain_until(gui, lambda: gui.tasks.stale_dropped >= 1))
        self.assertEqual(gui.lyrics_data["provider"], "Song B")
        self.assertEqual(gui.track_duration, 222.0)

    def test_new_track_clears_previous_censor_windows_immediately(self):
        gui = make_gui()
        gui.censor_intervals = ((5.0, 6.0),)
        with mock.patch("vynl.ui.app.enrich_track", return_value={}):
            gui.show_match(match("Song A"))
        self.assertEqual(gui.censor_intervals, ())

    def test_stale_artwork_is_not_applied(self):
        gui = make_gui()
        release = threading.Event()

        def slow_art(url, _resolver):
            release.wait(2)
            return ("image-for-" + url, ("#010101", "#020202", "#030303"))

        with mock.patch("vynl.ui.app.load_artwork", side_effect=slow_art), \
             mock.patch("vynl.ui.app.enrich_track", return_value={}):
            gui.show_match(match("Song A", artwork="a.jpg"))
            gui.show_match(match("Song B"))  # no artwork: cleared immediately
            release.set()
            self.assertTrue(drain_until(gui, lambda: gui.tasks.stale_dropped >= 1))
        self.assertIsNone(gui.artwork_source)

    def test_spotify_duration_for_old_track_is_rejected(self):
        gui = make_gui()
        gui.spotify_sync = True
        gui.spotify = mock.Mock()
        release = threading.Event()

        def pulse(title, *_args):
            if title == "Song A":
                release.wait(2)
            return SpotifyResult(True, device="Mac", duration_ms=999000)

        gui.spotify.sync_match.side_effect = pulse
        with mock.patch("vynl.ui.app.enrich_track", return_value={}):
            gui.show_match(match("Song A", duration=None))
            gui.track_arbiter.confident = False
            gui.show_match(match("Song B", duration=None))
            gui.spotify.sync_match.side_effect = lambda *_: SpotifyResult(True, device="Mac")
            release.set()
            drain_until(gui, lambda: gui.tasks.stale_dropped >= 1)
        self.assertIsNone(gui.track_duration)


class ShowMatchPolicyTests(unittest.TestCase):
    def test_wrong_match_does_not_replace_confident_track(self):
        gui = make_gui()
        with mock.patch("vynl.ui.app.enrich_track", return_value={}):
            gui.show_match(match("Song A", position=30.0, observed_at=100.0))
            gui.show_match(match("Song A", position=40.0, observed_at=110.0))
            gui.show_match(match("Song B", position=90.0, observed_at=118.0))
        self.assertEqual(gui.last_match[0], "Song A")
        gui.hero.itemconfigure.assert_any_call(gui.status,
                                               text="Possible new track • confirming…")

    def test_confirmed_backward_reposition_moves_clock_back(self):
        gui = make_gui()
        gui.peer_ip = None  # synthetic clocks: keep the real-time publisher out
        gui.jitter_delay_seconds = 0.0
        with mock.patch("vynl.ui.app.enrich_track", return_value={}):
            gui.show_match(match("Song A", position=120.0, observed_at=100.0))
            gui.show_match(match("Song A", position=130.0, observed_at=110.0))
            gui.last_displayed_elapsed = 130.0
            gui.show_match(match("Song A", position=60.0, observed_at=118.0))
            self.assertEqual(gui.last_displayed_elapsed, 130.0)  # one match: held
            gui.show_match(match("Song A", position=68.0, observed_at=126.0))
        self.assertAlmostEqual(gui.match_started_at, 126.0 - 68.0)
        self.assertAlmostEqual(gui.last_displayed_elapsed, 68.0)

    def test_silence_lets_the_next_record_switch_immediately(self):
        gui = make_gui()
        with mock.patch("vynl.ui.app.enrich_track", return_value={}):
            gui.show_match(match("Song A", position=30.0, observed_at=100.0))
            gui.show_match(match("Song A", position=40.0, observed_at=110.0))
            gui.track_arbiter.mark_silence()
            gui.show_match(match("Song B", position=15.0, observed_at=400.0))
        self.assertEqual(gui.last_match[0], "Song B")
        self.assertEqual(gui.track_generation, 2)


class BackgroundTasksTests(unittest.TestCase):
    def test_queue_is_bounded_and_never_blocks(self):
        tasks = BackgroundTasks(workers=1, max_pending=2)
        gate = threading.Event()
        try:
            results = [tasks.submit(gate.wait, 2) for _ in range(6)]
            self.assertIn(False, results)
            self.assertGreater(tasks.rejected, 0)
        finally:
            gate.set()
            tasks.close()

    def test_results_only_delivered_by_drain(self):
        tasks = BackgroundTasks(workers=1)
        seen = []
        tasks.submit(lambda: 7, on_result=seen.append)
        time.sleep(.1)
        self.assertEqual(seen, [])
        tasks.drain()
        self.assertEqual(seen, [7])
        tasks.close()

    def test_latest_lane_coalesces_queued_jobs(self):
        tasks = BackgroundTasks(workers=1)
        gate = threading.Event()
        ran = queue.Queue()

        def job(value):
            if value == 0:
                gate.wait(2)
            ran.put(value)

        for value in range(5):
            tasks.submit_latest("lane", job, value)
            time.sleep(.02)
        gate.set()
        time.sleep(.2)
        values = []
        while not ran.empty():
            values.append(ran.get())
        self.assertEqual(values, [0, 4])
        tasks.close()

    def test_errors_route_to_error_callback(self):
        tasks = BackgroundTasks(workers=1)
        errors = []
        tasks.submit(lambda: 1 / 0, on_error=errors.append)
        time.sleep(.1)
        tasks.drain()
        self.assertIsInstance(errors[0], ZeroDivisionError)
        tasks.close()


class NativeGradientTests(unittest.TestCase):
    def test_gradient_field_runs_bottom_left_to_top_right(self):
        image = render_gradient_field(("#ff0000", "#00ff00", "#0000ff"))
        self.assertEqual(image.size, (96, 54))
        self.assertGreater(image.getpixel((0, 53))[0], 200)       # start: first color
        self.assertGreater(image.getpixel((95, 0))[0], 150)       # end wraps to first
        middle = image.getpixel((48, 27))
        self.assertGreater(max(middle[1], middle[2]), middle[0])


class ArbiterResetTests(unittest.TestCase):
    def test_init_state_creates_independent_arbiters(self):
        self.assertIsInstance(make_gui().track_arbiter, TrackArbiter)
        self.assertIsNot(make_gui().track_arbiter, make_gui().track_arbiter)


if __name__ == "__main__":
    unittest.main()
