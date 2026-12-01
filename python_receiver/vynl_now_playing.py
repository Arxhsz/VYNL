#!/usr/bin/env python3
"""VYNL desktop receiver with optional background song recognition."""
import argparse

# Backward-compatible re-exports: the implementation lives in the vynl package.
from vynl.assets import bundled_asset
from vynl.core.audio_engine import (AUDIO_ACTIVE_RMS, AUDIO_SILENCE_SECONDS,
                                    OUTPUT_CEILING, AudioEngineMixin)
from vynl.core.connection_state import ConnectionState
from vynl.core.jitter_buffer import JitterBuffer
from vynl.core.protocol import (BLOCK_MS, CHANNELS, FRAMES, HEADER, HELLO, MASK,
                                PAYLOAD_BYTES, RATE, SILENCE, VYOK_TIMEOUT_S,
                                distance, parse_packet)
from vynl.integrations.spotify import (SPOTIFY_REDIRECT_URI, SPOTIFY_SCOPES,
                                       SpotifyConnect)
from vynl.outputs.chromecast import CAST_HTTP_PORT, LivePcmStream
from vynl.recognition.lyrics import (CENSORED_WORDS, _select_lyrics_record,
                                     build_censor_intervals, estimate_lyric_timing,
                                     lookup_lyrics, mask_explicit_words,
                                     parse_synced_lyrics)
from vynl.recognition.metadata import (_DURATION_CACHE, _best_catalog_duration,
                                       _catalog_score, _read_bytes, _read_json,
                                       lookup_track_duration, normalize_track_text,
                                       track_identity)
from vynl.recognition.shazam import (AUTO_RECOGNITION_INTERVAL,
                                     MIN_NEW_RECOGNITION_BLOCKS,
                                     MIN_NEW_RECOGNITION_SECONDS, RECOGNITION_BLOCKS,
                                     RECOGNITION_SECONDS, parse_recognition_result,
                                     recognize_file)
from vynl.settings import (DEFAULT_SETTINGS, SETTINGS_PATH, SPOTIFY_CONFIG,
                           get_vynl_app_dir, load_app_settings, save_app_settings)
from vynl.ui.app import VynlGui
from vynl.ui.drawing import rounded_rect_points
from vynl.ui.navigation import NAV_LOGO_FRAME_COUNT, NAV_LOGO_FRAME_MS

__all__ = [
    "AUDIO_ACTIVE_RMS", "AUDIO_SILENCE_SECONDS", "AUTO_RECOGNITION_INTERVAL",
    "AudioEngineMixin", "BLOCK_MS", "CAST_HTTP_PORT", "CENSORED_WORDS", "CHANNELS",
    "ConnectionState", "DEFAULT_SETTINGS", "FRAMES", "HEADER", "HELLO", "JitterBuffer",
    "LivePcmStream", "MASK", "MIN_NEW_RECOGNITION_BLOCKS", "MIN_NEW_RECOGNITION_SECONDS",
    "NAV_LOGO_FRAME_COUNT", "NAV_LOGO_FRAME_MS", "OUTPUT_CEILING", "PAYLOAD_BYTES",
    "RATE", "RECOGNITION_BLOCKS", "RECOGNITION_SECONDS", "SETTINGS_PATH", "SILENCE",
    "SPOTIFY_CONFIG", "SPOTIFY_REDIRECT_URI", "SPOTIFY_SCOPES", "SpotifyConnect",
    "VYOK_TIMEOUT_S", "VynlGui", "_DURATION_CACHE", "_best_catalog_duration",
    "_catalog_score", "_read_bytes", "_read_json", "_select_lyrics_record",
    "build_censor_intervals", "bundled_asset", "distance", "estimate_lyric_timing",
    "get_vynl_app_dir", "load_app_settings", "lookup_lyrics", "lookup_track_duration",
    "main", "mask_explicit_words", "normalize_track_text", "parse_packet",
    "parse_recognition_result", "parse_synced_lyrics", "recognize_file",
    "rounded_rect_points", "save_app_settings", "track_identity",
]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--device", help="VYNL IPv4 address; default uses broadcast discovery")
    parser.add_argument("--broadcast", default="255.255.255.255")
    parser.add_argument("--port", type=int, default=5004)
    parser.add_argument("--demo", action="store_true",
                        help="show the built-in synchronized-lyrics demo (original track)")
    args = parser.parse_args()
    from vynl.log_config import configure_logging
    configure_logging()
    # Before the first window exists, so the taskbar groups it under VYNL.
    from vynl.ui.window import set_windows_app_user_model_id
    set_windows_app_user_model_id()
    import tkinter as tk
    root = tk.Tk()
    VynlGui(root, args.device, args.broadcast, args.port, launch_demo=args.demo)
    root.mainloop()


if __name__ == "__main__":
    main()
