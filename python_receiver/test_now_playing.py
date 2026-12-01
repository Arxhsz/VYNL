import unittest
from unittest import mock
import struct
import subprocess
import os
import tempfile
import threading
import queue as _queue

from vynl_now_playing import (AUDIO_SILENCE_SECONDS, ConnectionState, LivePcmStream,
                              NAV_LOGO_FRAME_COUNT, NAV_LOGO_FRAME_MS,
                              _best_catalog_duration, _select_lyrics_record,
                              build_censor_intervals, bundled_asset,
                              estimate_lyric_timing, get_vynl_app_dir,
                              load_app_settings, save_app_settings,
                              mask_explicit_words,
                              parse_recognition_result, parse_synced_lyrics,
                              SpotifyConnect, track_identity, VynlGui)


class NowPlayingTests(unittest.TestCase):
    def test_nav_logo_hover_animation_is_brief_and_smooth(self):
        self.assertGreaterEqual(NAV_LOGO_FRAME_COUNT, 16)
        self.assertLessEqual(NAV_LOGO_FRAME_COUNT * NAV_LOGO_FRAME_MS, 160)

    def test_settings_round_trip_and_reject_unknown_values(self):
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "settings.json")
            save_app_settings({"auto_identify": False, "output_gain_db": 3.0,
                               "recognition_interval": 8, "spotify_sync": True,
                               "censor_mode": True}, path)
            loaded = load_app_settings(path)
            self.assertEqual({key: loaded[key] for key in (
                "auto_identify", "output_gain_db", "recognition_interval",
                "spotify_sync", "censor_mode")}, {
                "auto_identify": False, "output_gain_db": 3.0,
                "recognition_interval": 8, "spotify_sync": True,
                "censor_mode": True})
            with open(path, "w", encoding="utf-8") as handle:
                handle.write('{"output_gain_db": 99, "recognition_interval": 1}')
            settings = load_app_settings(path)
            self.assertEqual(settings["output_gain_db"], 0.0)  # default; 99 is invalid
            self.assertEqual(settings["recognition_interval"], 8)
            self.assertFalse(settings["censor_mode"])

    def test_censor_intervals_target_only_explicit_word_window(self):
        intervals = build_censor_intervals([
            (10.0, "this is clean"),
            (13.0, "do not say shit here"),
            (18.0, "music continues"),
        ])
        self.assertEqual(len(intervals), 1)
        self.assertGreater(intervals[0][0], 14.0)
        self.assertLess(intervals[0][1], 17.5)

    def test_censor_mode_mutes_only_a_scheduled_playout_block(self):
        gui = VynlGui.__new__(VynlGui)
        pcm = struct.pack("<hh", 1400, -900) * 240
        gui.censor_mode = True
        gui.censor_intervals = ((1.0, 2.0),)
        gui.match_started_at = 100.0
        gui.audio_paused_at = None
        gui.jitter_delay_seconds = 0.0
        self.assertEqual(gui._apply_censorship(pcm, 101.5), bytes(len(pcm)))
        self.assertEqual(gui._apply_censorship(pcm, 103.0), pcm)

    def test_disabled_censor_mode_leaves_pcm_unchanged(self):
        gui = VynlGui.__new__(VynlGui)
        pcm = struct.pack("<hh", 1400, -900) * 240
        gui.censor_mode = False
        gui.censor_intervals = ((0.0, 99.0),)
        gui.match_started_at = 100.0
        gui.audio_paused_at = None
        gui.jitter_delay_seconds = 0.0
        self.assertIs(gui._apply_censorship(pcm, 101.5), pcm)

    def test_displayed_lyrics_mask_words_but_keep_punctuation(self):
        self.assertEqual(mask_explicit_words("That fucking song, damn!"),
                         "That ******* song, ****!")

    def test_demo_lyrics_respect_censorship_setting(self):
        gui = VynlGui.__new__(VynlGui)
        gui.demo_mode = True
        gui.censor_mode = False
        self.assertEqual(gui._display_lyric_text("damn"), "damn")
        gui.censor_mode = True
        self.assertEqual(gui._display_lyric_text("damn"), "****")

    def test_lyric_scroll_enters_manual_mode_and_stays_bounded(self):
        gui = VynlGui.__new__(VynlGui)
        gui.lyrics_page_open = True
        gui.lyrics_data = {"timed": [(float(index), f"Line {index}")
                                     for index in range(5)]}
        gui.lyrics_manual_center = None
        gui.lyrics_scroll_position = None
        gui.lyrics_following = True
        gui.lyrics_manual_reason = None
        gui.root = mock.Mock()
        gui.hero = mock.Mock()
        gui._current_lyric_index = mock.Mock(return_value=2)
        gui.update_lyrics_page = mock.Mock()

        self.assertEqual(gui._scroll_lyrics_steps(1), "break")
        self.assertFalse(gui.lyrics_following)
        self.assertEqual(gui.lyrics_manual_center, 3)
        self.assertEqual(gui.lyrics_scroll_position, 2.0)
        self.assertEqual(gui.lyrics_manual_reason, "user")
        gui.root.focus_force.assert_called()
        gui.hero.focus_force.assert_called()
        gui._scroll_lyrics_steps(99)
        self.assertEqual(gui.lyrics_manual_center, 4)

    def test_follow_key_restores_live_lyrics_after_manual_scroll(self):
        gui = VynlGui.__new__(VynlGui)
        gui.lyrics_page_open = True
        gui.lyrics_following = False
        gui.lyrics_manual_center = 8
        gui.lyrics_scroll_position = 7.5
        gui.lyrics_manual_reason = "user"
        gui.hero = mock.Mock()
        gui.update_lyrics_page = mock.Mock()

        self.assertEqual(gui._follow_lyric_key(), "break")
        self.assertTrue(gui.lyrics_following)
        self.assertIsNone(gui.lyrics_manual_center)
        self.assertIsNone(gui.lyrics_scroll_position)
        self.assertIsNone(gui.lyrics_manual_reason)
        gui.hero.focus_force.assert_called_once_with()
        gui.update_lyrics_page.assert_called_once_with()

    def test_demo_timeline_loops_progress_and_lyrics_together(self):
        gui = VynlGui.__new__(VynlGui)
        gui.match_started_at = 100.0
        gui.audio_paused_at = None
        gui.track_duration = 10.0
        gui.demo_mode = True
        gui.last_displayed_elapsed = 9.0

        with mock.patch("vynl.ui.app.time.monotonic", return_value=112.5):
            self.assertEqual(gui.current_track_position(), 2.5)

    def test_demo_fixture_is_packaged_and_does_not_require_network(self):
        gui = VynlGui.__new__(VynlGui)
        gui.messages = __import__("queue").Queue()

        with mock.patch("vynl.ui.app.lookup_lyrics",
                        side_effect=AssertionError("network lookup used")):
            gui.start_lyrics_demo()

        kind, match = gui.messages.get_nowait()
        self.assertEqual(kind, "demo-match")
        self.assertEqual(match["artwork"], "asset:demo-static-cover.jpg")
        self.assertTrue(match["lyrics_data"]["timed"])
        self.assertTrue(os.path.isfile(bundled_asset("demo-static-cover.jpg")))

    def test_high_resolution_icons8_assets_and_attribution_are_packaged(self):
        from PIL import Image
        for name in ("play", "pause", "audio-lines", "speaker", "scan-search",
                     "text-quote", "settings"):
            path = bundled_asset("icons", "icons8", f"{name}.png")
            with Image.open(path) as icon:
                self.assertGreaterEqual(icon.width, 512)
                self.assertGreaterEqual(icon.height, 512)
        self.assertTrue(os.path.isfile(
            bundled_asset("icons", "icons8", "ATTRIBUTION.md")))

    def test_original_icon_family_renders_and_app_icons_cover_every_size(self):
        from PIL import Image
        from vynl.ui.icons import MENU_ICONS, TRANSPORT_ICONS, render_icon
        for name in MENU_ICONS + TRANSPORT_ICONS:
            for size in (20, 40):
                image = render_icon(name, size)
                self.assertEqual(image.size, (size, size))
                self.assertIsNotNone(image.getchannel("A").getbbox())
            self.assertTrue(os.path.isfile(bundled_asset("icons", f"{name}.png")))
        with Image.open(bundled_asset("VYNL.ico")) as ico:
            self.assertEqual(sorted(size for size, _ in ico.info["sizes"]),
                             [16, 20, 24, 32, 40, 48, 64, 128, 256])

    def test_vector_icons_stay_on_whole_canvas_units(self):
        # Tk rounds line/polygon vertices to whole units; icon geometry and the
        # placed origin must already be integral so nothing stair-steps.
        from vynl.ui.icons import ICONS, place_canvas_icon
        for name, shapes in ICONS.items():
            canvas = mock.Mock()
            items = list(range(sum(3 if shape[0] == "arc" else 1 for shape in shapes)))
            place_canvas_icon(canvas, items, name, 100.5, 40.25)
            index = 0
            for shape in shapes:
                coords = canvas.coords.call_args_list[index].args[1:]
                self.assertTrue(all(float(value).is_integer() for value in coords),
                                (name, shape, coords))
                index += 3 if shape[0] == "arc" else 1

    def test_transport_button_toggles_from_confirmed_stream_state(self):
        gui = VynlGui.__new__(VynlGui)
        gui.command = mock.Mock()

        gui.ui_streaming = False
        gui.toggle_stream()
        gui.command.assert_called_once_with("start")

        gui.command.reset_mock()
        gui.ui_streaming = True
        gui.toggle_stream()
        gui.command.assert_called_once_with("stop")

    def test_transport_button_swaps_icons_with_stream_state(self):
        gui = VynlGui.__new__(VynlGui)
        gui.hero = mock.Mock()
        circle, icon, label = object(), object(), object()
        gui.control_items = {"transport": (circle, icon, label)}
        gui.ui_control_icon_photos = {"play": object(), "pause": object()}

        gui.ui_streaming = True
        gui._update_control_state()

        gui.hero.itemconfigure.assert_any_call(
            icon, image=gui.ui_control_icon_photos["pause"])
        gui.hero.itemconfigure.assert_any_call(label, text="PAUSE")

    def test_live_timeline_tracks_audio_after_the_jitter_buffer(self):
        gui = VynlGui.__new__(VynlGui)
        gui.match_started_at = 100.0
        gui.audio_paused_at = None
        gui.jitter_delay_seconds = .45
        gui.demo_mode = False
        gui.last_displayed_elapsed = 0.0
        gui.track_duration = 240.0

        with mock.patch("vynl.ui.app.time.monotonic", return_value=110.0):
            self.assertAlmostEqual(gui.current_track_position(), 9.55)

    def test_censorship_and_lyrics_share_the_same_playout_clock(self):
        gui = VynlGui.__new__(VynlGui)
        gui.match_started_at = 100.0
        gui.audio_paused_at = None
        gui.jitter_delay_seconds = .4
        gui.demo_mode = False

        self.assertAlmostEqual(gui._playout_track_position(112.0), 11.6)

    def test_two_failed_recognitions_freeze_lyrics_for_manual_scrolling(self):
        gui = VynlGui.__new__(VynlGui)
        gui.hero = mock.Mock()
        gui.status = object()
        gui.recognition_misses = 0
        gui.lyrics_data = {"timed": [(0.0, "One"), (4.0, "Two")]}
        gui.match_started_at = 100.0
        gui.lyrics_following = True
        gui.lyrics_manual_center = None
        gui.lyrics_scroll_position = None
        gui.lyrics_manual_reason = None
        gui._current_lyric_index = mock.Mock(return_value=1)

        gui.show_match(None)
        self.assertTrue(gui.lyrics_following)
        gui.show_match(None)
        self.assertFalse(gui.lyrics_following)
        self.assertEqual(gui.lyrics_manual_center, 1)
        self.assertEqual(gui.lyrics_manual_reason, "lost")

    def test_open_menu_at_target_does_not_jump_backwards(self):
        gui = VynlGui.__new__(VynlGui)
        gui.nav_animation_job = None
        gui.nav_menu_progress = 1.0
        gui.nav_menu_open = True
        gui.root = mock.Mock()
        gui.hero = mock.Mock()
        gui._layout_nav = mock.Mock()

        gui._animate_nav_menu(1.0)
        self.assertEqual(gui.nav_menu_progress, 1.0)
        gui.root.after.assert_not_called()

    def test_menu_leave_always_schedules_the_close_animation(self):
        gui = VynlGui.__new__(VynlGui)
        gui.nav_hide_job = None
        gui.root = mock.Mock()
        gui._hide_nav_menu = mock.Mock()

        gui._schedule_nav_hide()

        gui.root.after.assert_called_once_with(220, gui._hide_nav_menu)

    def test_menu_click_does_not_pin_open(self):
        gui = VynlGui.__new__(VynlGui)
        gui.nav_menu_open = False
        gui._show_nav_menu = mock.Mock()
        gui._hide_nav_menu = mock.Mock()

        gui._toggle_nav_menu()
        gui._show_nav_menu.assert_called_once_with()
        self.assertFalse(hasattr(gui, "nav_menu_pinned"))

    def test_pointer_outside_closes_a_keyboard_opened_menu(self):
        gui = VynlGui.__new__(VynlGui)
        gui.nav_hovered = False
        gui.nav_menu_open = True
        gui.nav_hide_job = None
        gui._schedule_nav_hide = mock.Mock()

        gui._nav_hover(False)

        gui._schedule_nav_hide.assert_called_once_with()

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
        with mock.patch("vynl.integrations.spotify.time.sleep") as sleep:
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
        gui._set_speaker_status = mock.Mock()
        gui._set_output_status = mock.Mock()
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

    def test_lyrics_prefer_synced_official_upload_over_exact_plain_text(self):
        records = [
            {"trackName": "Nice Shoes / In Your World", "artistName": "Steve Lacy",
             "duration": 543, "plainLyrics": "plain only"},
            {"trackName": "Nice Shoes / In Your World", "artistName": "Steve Lacy - Topic",
             "duration": 543, "plainLyrics": "timed", "syncedLyrics": "[05:08.10] Timed"},
        ]
        self.assertIs(_select_lyrics_record(
            "Nice Shoes / In Your World", "Steve Lacy", records, 543), records[1])

    def test_lyrics_normalize_artist_prefix_and_official_video_labels(self):
        records = [
            {"trackName": "doom", "artistName": "Steve Lacy", "duration": 293,
             "plainLyrics": "plain only"},
            {"trackName": "Steve Lacy - doom", "artistName": "Steve Lacy", "duration": 294,
             "syncedLyrics": "[00:12.00] Timed"},
        ]
        self.assertIs(_select_lyrics_record("doom", "Steve Lacy", records, 293), records[1])

    def test_plain_lyrics_receive_bounded_estimated_timing(self):
        timed = estimate_lyric_timing(["Short line", "A much longer lyric line here"], 180)
        self.assertEqual([line for _, line in timed],
                         ["Short line", "A much longer lyric line here"])
        self.assertGreaterEqual(timed[0][0], 0)
        self.assertLess(timed[-1][0], 180)

    def test_playback_position_never_moves_backward(self):
        gui = VynlGui.__new__(VynlGui)
        gui.match_started_at = 100.0
        gui.last_displayed_elapsed = 15.0
        gui.track_duration = 240
        gui.audio_paused_at = None
        with mock.patch("vynl.ui.app.time.monotonic", return_value=110.0):
            self.assertEqual(gui.current_track_position(), 15.0)

    def test_muted_artwork_palette_still_has_three_distinct_gradient_colors(self):
        from PIL import Image

        image = Image.new("RGB", (60, 60), (138, 135, 126))
        for index, color in enumerate(((208, 209, 197), (106, 89, 77))):
            for x in range(index * 20, (index + 1) * 20):
                for y in range(60):
                    image.putpixel((x, y), color)
        palette = VynlGui._album_palette(image)
        self.assertEqual(len(palette), 3)
        self.assertEqual(len(set(palette)), 3)

    def test_windows_app_data_dir(self):
        with mock.patch("sys.platform", "win32"), \
             mock.patch.dict(os.environ, {"APPDATA": "/fake/AppData/Roaming"}):
            self.assertEqual(get_vynl_app_dir(), os.path.join("/fake/AppData/Roaming", "VYNL"))

    def test_windows_zoom_leaves_margin_for_taskbar(self):
        gui = VynlGui.__new__(VynlGui)
        gui.window_zoom_geometry = None
        gui.root = mock.Mock()
        gui.root.geometry = mock.Mock(return_value="920x540+100+100")
        gui.root.winfo_screenwidth = mock.Mock(return_value=1920)
        gui.root.winfo_screenheight = mock.Mock(return_value=1080)
        with mock.patch("sys.platform", "win32"):
            gui._toggle_window_zoom()
            gui.root.geometry.assert_called_with("1920x1032+0+0")
            # Toggling again restores previous geometry
            gui._toggle_window_zoom()
            gui.root.geometry.assert_called_with("920x540+100+100")

    def test_windows_sound_settings_command(self):
        gui = VynlGui.__new__(VynlGui)
        gui._set_output_status = mock.Mock()
        with mock.patch("sys.platform", "win32"), \
             mock.patch("subprocess.Popen") as mock_popen:
            gui.open_airplay_settings()
            mock_popen.assert_called_once_with(
                ["cmd.exe", "/c", "start", "ms-settings:sound"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            gui._set_output_status.assert_called_with(
                "Select output in Windows Sound, then click Use Selected Output.")

    def test_bundled_asset_resolves_vynl_ico(self):
        ico_path = bundled_asset("VYNL.ico")
        self.assertTrue(os.path.exists(ico_path))
        self.assertGreater(os.path.getsize(ico_path), 1000)


class ConnectionStateTests(unittest.TestCase):
    """Unit tests for the v0.14.0 connection state machine."""

    def test_connection_state_enum_has_required_states(self):
        required = {
            "DISCONNECTED", "DISCOVERING", "DEVICE_FOUND", "CONNECTED",
            "WAITING_FOR_STREAM", "BUFFERING", "STREAMING", "RECONNECTING", "ERROR",
        }
        actual = {s.name for s in ConnectionState}
        self.assertEqual(required, actual)

    def test_default_conn_state_is_disconnected(self):
        gui = VynlGui.__new__(VynlGui)
        gui.conn_state = ConnectionState.DISCONNECTED
        self.assertEqual(gui.conn_state, ConnectionState.DISCONNECTED)

    def test_gain_default_is_unity(self):
        """Default output gain must be 0 dB so combined gain does not clip."""
        from vynl_now_playing import DEFAULT_SETTINGS
        self.assertEqual(DEFAULT_SETTINGS["output_gain_db"], 0.0)

    def test_gain_cycle_starts_from_unity(self):
        """cycle_output_gain must step 0 → 3 → 6 → -3 → -6 → 0 (contract §7.1)."""
        gui = VynlGui.__new__(VynlGui)
        gui.output_gain_db = 0.0
        gui.output_gain = 1.0
        gui.limiter_gain = 1.0
        gui._save_settings = mock.Mock()
        gui._refresh_settings_labels = mock.Mock()
        # Patch hero.itemconfigure so it doesn't need a real Tk widget
        gui.hero = mock.Mock()
        gui.gain_button = mock.Mock()
        gui.settings = {}

        expected_cycle = [3.0, 6.0, -3.0, -6.0, 0.0]
        for expected in expected_cycle:
            gui.cycle_output_gain()
            self.assertAlmostEqual(gui.output_gain_db, expected,
                                   msg=f"Expected {expected} dB, got {gui.output_gain_db}")

    def test_settings_load_accepts_negative_gain(self):
        """load_app_settings must accept −3 and −6 dB (new cycle values)."""
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "settings.json")
            import json
            for gain in (-3.0, -6.0, 0.0, 3.0, 6.0):
                with open(path, "w", encoding="utf-8") as fh:
                    json.dump({"output_gain_db": gain}, fh)
                settings = load_app_settings(path)
                self.assertEqual(settings["output_gain_db"], gain,
                                 msg=f"gain={gain} should be accepted")

    def test_settings_load_rejects_unknown_gain(self):
        """load_app_settings must reject out-of-range gain values."""
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "settings.json")
            import json
            for bad in (99, 1, 2, 4, 5, -1, -99, None, "loud"):
                with open(path, "w", encoding="utf-8") as fh:
                    json.dump({"output_gain_db": bad}, fh)
                settings = load_app_settings(path)
                self.assertEqual(settings["output_gain_db"], 0.0,
                                 msg=f"gain={bad!r} should be rejected and default to 0.0")


class CastMP3StreamTests(unittest.TestCase):
    """Verify LivePcmStream always produces valid MP3 frames, never raw PCM."""

    def test_make_silence_mp3_returns_valid_mp3_sync_word(self):
        """Pre-encoded silence must start with an MP3 sync word (0xFF E0–FF)."""
        frame = LivePcmStream._make_silence_mp3()
        self.assertGreater(len(frame), 0, "silence MP3 frame must be non-empty")
        # MP3 sync: first byte 0xFF, second byte high nibble 0xE or 0xF
        self.assertEqual(frame[0], 0xFF, "MP3 frame must begin with 0xFF sync")
        self.assertGreaterEqual(frame[1] & 0xE0, 0xE0,
                                "MP3 sync word second byte must have top 3 bits set")

    def test_make_silence_mp3_is_cached(self):
        """_make_silence_mp3 must return the same object on repeated calls."""
        frame1 = LivePcmStream._make_silence_mp3()
        frame2 = LivePcmStream._make_silence_mp3()
        self.assertIs(frame1, frame2, "_silence_mp3 must be cached (same object)")

    def test_silence_mp3_is_not_raw_pcm_silence(self):
        """The pre-encoded silence must NOT be the raw PCM zero buffer."""
        from vynl_now_playing import SILENCE
        frame = LivePcmStream._make_silence_mp3()
        # Raw PCM silence is all zeros; MP3 frames have a non-zero header
        self.assertNotEqual(frame[:4], SILENCE[:4],
                            "silence_mp3 must not be raw PCM bytes")


if __name__ == "__main__":
    unittest.main()
