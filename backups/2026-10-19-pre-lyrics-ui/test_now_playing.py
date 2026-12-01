import unittest
from unittest import mock
import struct

from vynl_now_playing import (AUDIO_SILENCE_SECONDS, LivePcmStream,
                              _best_catalog_duration, _select_lyrics_record,
                              parse_recognition_result, parse_synced_lyrics,
                              SpotifyConnect, track_identity, VynlGui)


class NowPlayingTests(unittest.TestCase):
    def test_parses_track_and_artwork(self):
        result = parse_recognition_result({
            "matches": [{"offset": 82.25}, {"offset": 82.5}],
            "track": {"title": "Song", "subtitle": "Artist",
                      "images": {"coverarthq": "https://example/art.jpg"},
                      "url": "https://example/song", "duration": 218.4}
        })
        self.assertEqual(result["title"], "Song")
        self.assertEqual(result["artist"], "Artist")
        self.assertEqual(result["artwork"], "https://example/art.jpg")
        self.assertEqual(result["duration"], 218.4)
        self.assertEqual(result["match_offset"], 82.375)

    def test_no_track_is_no_match(self):
        self.assertIsNone(parse_recognition_result({"matches": []}))

    def test_track_identity_ignores_edition_labels(self):
        self.assertEqual(track_identity("Song (2024 Remaster)", "Artist & Friend"),
                         track_identity("Song", "Artist and Friend"))

    def test_duration_uses_matching_release_instead_of_first_result(self):
        candidates = [
            ("Another Song", "Different Artist", 180),
            ("The Record", "VYNL Band", 243),
            ("The Record (Live)", "VYNL Band", 390),
        ]
        self.assertEqual(_best_catalog_duration("The Record", "VYNL Band", candidates), 243)

    def test_receiver_gain_boosts_quiet_audio_without_clipping(self):
        gui = VynlGui.__new__(VynlGui)
        gui.output_gain = 10 ** (3 / 20)
        gui.limiter_gain = gui.output_gain
        quiet = struct.pack("<hhhh", 1000, -1000, 2000, -2000)
        boosted = struct.unpack("<hhhh", gui._apply_output_gain(quiet))
        self.assertGreater(boosted[0], 1000)
        loud = struct.pack("<hhhh", 32000, -32000, 30000, -30000)
        protected = struct.unpack("<hhhh", gui._apply_output_gain(loud))
        self.assertLessEqual(max(abs(value) for value in protected), 32000)

    def test_spotify_pkce_challenge_is_url_safe(self):
        challenge = SpotifyConnect._pkce_challenge("a" * 64)
        self.assertNotIn("=", challenge)
        self.assertRegex(challenge, r"^[A-Za-z0-9_-]+$")

    def test_spotify_selects_active_unrestricted_device(self):
        spotify = SpotifyConnect.__new__(SpotifyConnect)
        spotify._api = lambda *_args: {"devices": [
            {"id": "speaker", "name": "Living Room", "is_active": True,
             "is_restricted": False},
            {"id": "blocked", "name": "Blocked", "is_active": False,
             "is_restricted": True},
        ]}
        self.assertEqual(spotify.preferred_device()["id"], "speaker")

    def test_spotify_search_rejects_unrelated_track(self):
        spotify = SpotifyConnect.__new__(SpotifyConnect)
        spotify._api = lambda *_args: {"tracks": {"items": [{
            "uri": "spotify:track:nope", "name": "Different Song",
            "artists": [{"name": "Someone Else"}],
        }]}}
        self.assertIsNone(spotify.find_track_uri("The Record", "VYNL Band"))

    def test_spotify_starts_at_measured_record_position(self):
        spotify = SpotifyConnect.__new__(SpotifyConnect)
        calls = []
        spotify.find_track = lambda *_args: {
            "uri": "spotify:track:test", "duration_ms": 240000}
        spotify.preferred_device = lambda: {"id": "mac", "name": "Mac"}
        spotify._api = lambda method, path, body=None: calls.append((method, path, body))
        device, duration = spotify.play_match("Song", "Artist", 83.25)
        self.assertEqual((device, duration), ("Mac", 240000))
        self.assertEqual(calls[0][2]["position_ms"], 83250)

    def test_spotify_activity_pulse_mutes_pauses_and_restores(self):
        spotify = SpotifyConnect.__new__(SpotifyConnect)
        calls = []
        spotify.find_track = lambda *_args: {
            "uri": "spotify:track:test", "duration_ms": 240000}
        spotify.preferred_device = lambda **_kwargs: {
            "id": "mac", "name": "Mac", "volume_percent": 72,
            "supports_volume": True, "type": "Computer"}
        spotify._api = lambda method, path, body=None: calls.append((method, path, body))
        with mock.patch("vynl_now_playing.time.sleep") as sleep:
            spotify.pulse_match("Song", "Artist", 83.25)
        self.assertIn("volume_percent=0", calls[0][1])
        self.assertEqual(calls[1][2]["position_ms"], 83250)
        self.assertIn("/pause?", calls[2][1])
        self.assertIn("volume_percent=72", calls[3][1])
        self.assertEqual([call.args[0] for call in sleep.call_args_list], [.10, .35, .05])

    def test_cast_mutes_only_local_output(self):
        gui = VynlGui.__new__(VynlGui)
        pcm = struct.pack("<hhhh", 1000, -1000, 2000, -2000)
        gui.local_output_muted = False
        self.assertEqual(gui._mac_output_pcm(pcm), pcm)
        gui.local_output_muted = True
        self.assertEqual(gui._mac_output_pcm(pcm), bytes(len(pcm)))

    def test_airplay_apply_reopens_current_default_output(self):
        gui = VynlGui.__new__(VynlGui)
        old_stream = mock.Mock()
        new_stream = mock.Mock()
        gui.stream = old_stream
        gui._new_output_stream = mock.Mock(return_value=new_stream)
        gui.speaker_status = mock.Mock()
        gui.active_cast = None
        gui.local_output_muted = True
        fake_sd = mock.Mock()
        fake_sd.query_devices.return_value = {"name": "Living Room AirPlay"}
        with mock.patch.dict("sys.modules", {"sounddevice": fake_sd}):
            gui.apply_system_output()
        old_stream.stop.assert_called_once()
        old_stream.close.assert_called_once()
        new_stream.start.assert_called_once()
        self.assertFalse(gui.local_output_muted)

    def test_sustained_silence_pauses_but_short_quiet_passage_does_not(self):
        gui = VynlGui.__new__(VynlGui)
        gui.capture_has_audio = False
        gui.last_audio_signal = 0.0
        gui.last_audio_rms = 0
        gui.messages = __import__("queue").Queue()
        active = struct.pack("<hh", 200, -200) * 240
        silence = bytes(len(active))
        gui._track_signal_level(active, now=1.0)
        self.assertEqual(gui.messages.get_nowait()[0], "audio-active")
        gui._track_signal_level(silence, now=1.0 + AUDIO_SILENCE_SECONDS - .1)
        self.assertTrue(gui.capture_has_audio)
        gui._track_signal_level(silence, now=1.0 + AUDIO_SILENCE_SECONDS)
        self.assertEqual(gui.messages.get_nowait()[0], "audio-silence")

    def test_live_cast_publish_is_idle_until_stream_starts(self):
        stream = LivePcmStream(__import__("threading").Event())
        stream.publish(bytes(960))
        self.assertTrue(stream.pcm_queue.empty())

    def test_synced_lyrics_parser_orders_timestamped_lines(self):
        value = "[00:12.50] Second\nmetadata\n[00:03.20] First"
        self.assertEqual(parse_synced_lyrics(value), [(3.2, "First"), (12.5, "Second")])

    def test_lyrics_reject_wrong_duration_edition(self):
        records = [
            {"trackName": "The Record", "artistName": "VYNL Band", "duration": 360},
            {"trackName": "The Record", "artistName": "VYNL Band", "duration": 241},
        ]
        self.assertEqual(_select_lyrics_record("The Record", "VYNL Band", records, 243),
                         records[1])

    def test_playback_position_never_moves_backward(self):
        gui = VynlGui.__new__(VynlGui)
        gui.match_started_at = 100.0
        gui.last_displayed_elapsed = 15.0
        gui.track_duration = 240
        gui.audio_paused_at = None
        with mock.patch("vynl_now_playing.time.monotonic", return_value=110.0):
            self.assertEqual(gui.current_track_position(), 15.0)


if __name__ == "__main__":
    unittest.main()
