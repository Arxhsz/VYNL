"""LRC parsing, instrumental gaps, lyric guards, censor plans, and enrichment cache."""
import unittest
from unittest import mock

from vynl.recognition import enrichment
from vynl.recognition.enrichment import TrackCache, enrich_track
from vynl.recognition.lyrics import (GAP_MARKER, build_censor_intervals, build_censor_plan,
                                     lookup_lyrics, lyrics_timing_mismatch, parse_lrc,
                                     parse_synced_lyrics, parse_synced_lyrics_detail,
                                     prepare_lyrics, with_instrumental_markers)
from vynl.recognition import metadata


class LrcParsingTests(unittest.TestCase):
    def test_millisecond_and_colon_fraction_timestamps(self):
        value = "[01:02.345] Milli\n[00:03:50] Colon variant\n[00:04.5] Tenths"
        self.assertEqual(parse_synced_lyrics(value),
                         [(3.5, "Colon variant"), (4.5, "Tenths"), (62.345, "Milli")])

    def test_multiple_timestamps_per_line(self):
        value = "[00:10.00][00:40.00][01:10.00]Chorus line\n[00:20.00]Verse"
        self.assertEqual(parse_synced_lyrics(value),
                         [(10.0, "Chorus line"), (20.0, "Verse"),
                          (40.0, "Chorus line"), (70.0, "Chorus line")])

    def test_offset_tag_shifts_all_lines(self):
        # Positive offset shows lyrics earlier (LRC convention).
        value = "[offset:+500]\n[00:10.00]Line\n[00:00.20]Early"
        self.assertEqual(parse_synced_lyrics(value), [(0.0, "Early"), (9.5, "Line")])
        value = "[offset:-250]\n[00:10.00]Line"
        self.assertEqual(parse_synced_lyrics(value), [(10.25, "Line")])

    def test_blank_timestamped_lines_are_breaks_not_lyrics(self):
        timed, words, breaks = parse_synced_lyrics_detail(
            "[00:05.00]Sing\n[00:08.00]\n[00:30.00]Again")
        self.assertEqual(timed, [(5.0, "Sing"), (30.0, "Again")])
        self.assertIsNone(words)
        self.assertEqual(breaks, [8.0])

    def test_enhanced_word_tags_give_verified_word_times(self):
        value = "[00:12.00]<00:12.00>Hey <00:12.40>you <00:12.90>there <00:13.60>"
        entries = parse_lrc(value)
        self.assertEqual(entries[0][1], "Hey you there")
        words = entries[0][2]
        self.assertEqual([word for _, _, word, _ in words], ["Hey", "you", "there"])
        self.assertEqual(words[1][:2], (12.4, 12.9))
        self.assertEqual(words[2][:2], (12.9, 13.6))
        self.assertTrue(all(verified for *_, verified in words))
        # parse_synced_lyrics strips word tags for display.
        self.assertEqual(parse_synced_lyrics(value), [(12.0, "Hey you there")])

    def test_word_tags_follow_offset_and_repeated_stamps(self):
        value = "[offset:1000]\n[00:10.00][00:30.00]<00:10.00>Go <00:10.50>now"
        entries = parse_lrc(value)
        self.assertEqual([entry[0] for entry in entries], [9.0, 29.0])
        self.assertEqual(entries[1][2][1][0], 29.5)
        self.assertEqual(entries[0][2][0][0], 9.0)

    def test_lookup_returns_word_timing_and_breaks(self):
        record = {"trackName": "Song", "artistName": "Artist", "duration": 200,
                  "syncedLyrics": "[00:10.00]<00:10.00>Hello <00:10.50>world\n[00:12.00]\n"
                                  "[00:40.00]Plain line"}
        with mock.patch("vynl.recognition.lyrics._read_json",
                        side_effect=lambda url: [record] if "lrclib" in url else {}):
            data = lookup_lyrics("Song", "Artist", 200)
        self.assertEqual(data["timed"], [(10.0, "Hello world"), (40.0, "Plain line")])
        self.assertEqual(data["breaks"], [12.0])
        self.assertIsNone(data["words"][1])
        self.assertTrue(data["words"][0][0][3])


class InstrumentalGapTests(unittest.TestCase):
    def test_long_intro_break_and_outro_get_neutral_markers(self):
        timed = [(15.0, "first line here"), (18.0, "second line"), (60.0, "after break")]
        display = with_instrumental_markers(timed, duration=120.0)
        texts = [text for _, text in display]
        self.assertEqual(texts, [GAP_MARKER, "first line here", "second line", GAP_MARKER,
                                 "after break", GAP_MARKER])
        marker_time = display[3][0]
        self.assertGreater(marker_time, 18.0)
        self.assertLess(marker_time, 26.0)

    def test_short_gaps_get_no_marker(self):
        timed = [(2.0, "one"), (6.0, "two"), (12.0, "three")]
        self.assertEqual(with_instrumental_markers(timed, duration=16.0), timed)

    def test_explicit_lrc_break_bounds_the_line(self):
        timed = [(5.0, "a very long line with many many words in it"), (40.0, "next")]
        display = with_instrumental_markers(timed, breaks=[7.0])
        self.assertEqual(display[1], (7.0, GAP_MARKER))


class LyricsGuardTests(unittest.TestCase):
    def synced(self, duration=200.0):
        return {"duration": duration, "timed": [(10.0, "Line one"), (20.0, "fuck that")],
                "plain": ["Line one", "fuck that"], "estimated": False, "provider": "LRCLIB"}

    def test_duration_mismatch_downgrades_to_estimated_and_disables_censor(self):
        self.assertEqual(lyrics_timing_mismatch(self.synced(260.0), 200.0), "duration mismatch")
        data = prepare_lyrics(self.synced(260.0), 200.0)
        self.assertTrue(data["estimated"])
        self.assertEqual(data["sync_rejected"], "duration mismatch")
        self.assertEqual(data["censor"]["intervals"], ())

    def test_timestamps_past_catalog_end_are_rejected(self):
        data = self.synced(None)
        data["timed"].append((250.0, "too late"))
        self.assertEqual(lyrics_timing_mismatch(data, 200.0), "timestamps past end")

    def test_matching_duration_keeps_sync_and_builds_plan(self):
        data = prepare_lyrics(self.synced(201.0), 200.0)
        self.assertFalse(data["estimated"])
        self.assertEqual(data["censor"]["mode"], "estimated")
        self.assertTrue(data["censor"]["intervals"])
        self.assertEqual(data["display"][0], (0.0, GAP_MARKER))

    def test_demo_style_list_lines_are_normalized(self):
        data = prepare_lyrics({"timed": [[1.0, "a"], [2.0, "b"]], "estimated": False}, None)
        self.assertEqual(data["timed"], [(1.0, "a"), (2.0, "b")])


class CensorPlanTests(unittest.TestCase):
    def test_estimated_windows_are_tight_and_labelled(self):
        plan = build_censor_plan([(10.0, "clean words"), (13.0, "do not say shit here"),
                                  (18.0, "more")])
        self.assertEqual(plan["mode"], "estimated")
        (start, end), = plan["intervals"]
        self.assertEqual(plan["verified"], (False,))
        # Word slot 3 of 5 across 13..18 s with 60 ms padding.
        self.assertAlmostEqual(start, 15.94)
        self.assertAlmostEqual(end, 17.06)

    def test_word_tags_give_verified_padded_windows(self):
        timed, words, _ = parse_synced_lyrics_detail(
            "[00:20.00]<00:20.00>what <00:20.30>the <00:20.55>fuck <00:20.90>man <00:21.40>")
        plan = build_censor_plan(timed, words)
        self.assertEqual(plan["mode"], "verified")
        (start, end), = plan["intervals"]
        self.assertAlmostEqual(start, 20.49)
        self.assertAlmostEqual(end, 20.96)

    def test_mixed_sources_report_mixed(self):
        timed, words, _ = parse_synced_lyrics_detail(
            "[00:20.00]<00:20.00>damn <00:20.40>it\n[00:25.00]oh shit no")
        plan = build_censor_plan(timed, words)
        self.assertEqual(plan["mode"], "mixed")
        self.assertEqual(plan["verified"], (True, False))

    def test_premasked_word_is_flagged_and_clean_lyrics_produce_no_mode(self):
        self.assertTrue(build_censor_intervals([(0.0, "f*** it"), (2.0, "x")]))
        self.assertIsNone(build_censor_plan([(0.0, "all clean")])["mode"])

    def test_line_before_long_break_is_not_smeared_across_it(self):
        intervals = build_censor_intervals([(10.0, "shit happens"), (60.0, "later")])
        self.assertLess(intervals[0][1], 14.0)


class EnrichmentTests(unittest.TestCase):
    def test_cache_by_identity_avoids_repeat_lookups(self):
        cache = TrackCache()
        durations = mock.Mock(return_value=200.0)
        lyrics = mock.Mock(return_value={"duration": 200.0, "timed": [(1.0, "x")],
                                         "estimated": False})
        for title in ("Song", "Song (2019 Remaster)"):
            result = enrich_track(title, "Artist", None, None, None, cache, durations, lyrics)
        self.assertEqual(durations.call_count, 1)
        self.assertEqual(lyrics.call_count, 1)
        self.assertEqual(result["duration"], 200.0)
        self.assertIn("display", result["lyrics_data"])

    def test_failed_lookups_expire_and_retry(self):
        clock = [0.0]
        cache = TrackCache(clock=lambda: clock[0])
        lyrics = mock.Mock(return_value=None)
        enrich_track("Song", "Artist", 100.0, None, None, cache, mock.Mock(), lyrics)
        enrich_track("Song", "Artist", 100.0, None, None, cache, mock.Mock(), lyrics)
        self.assertEqual(lyrics.call_count, 1)
        clock[0] = enrichment.NEGATIVE_TTL + 1
        enrich_track("Song", "Artist", 100.0, None, None, cache, mock.Mock(), lyrics)
        self.assertEqual(lyrics.call_count, 2)

    def test_duration_lookup_does_not_cache_network_failure(self):
        metadata._DURATION_CACHE.clear()
        with mock.patch("vynl.recognition.metadata._read_json", side_effect=OSError("down")), \
             mock.patch("vynl.recognition.lyrics._read_json", side_effect=OSError("down")):
            self.assertIsNone(metadata.lookup_track_duration("Offline", "Artist"))
        self.assertNotIn(metadata.track_identity("Offline", "Artist"), metadata._DURATION_CACHE)


if __name__ == "__main__":
    unittest.main()
