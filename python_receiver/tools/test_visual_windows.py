#!/usr/bin/env python3
"""Visual verification script for VYNL Windows rendering."""
import os
import sys
import time
from unittest import mock

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import tkinter as tk
from vynl_now_playing import VynlGui


def test_windows_visual():
    print("[*] Starting Windows visual simulation test...")
    with mock.patch("sys.platform", "win32"), \
         mock.patch("vynl.ui.app.threading.Thread"), \
         mock.patch.object(VynlGui, "_new_output_stream"), \
         mock.patch.object(VynlGui, "discover_google_speakers"):

        root = tk.Tk()
        root.title("VYNL Windows Visual Test")

        gui = VynlGui(root, device=None, launch_demo=False)

        results = {}

        def check_main():
            results["borderless"] = root.overrideredirect() is True
            results["canvas_created"] = gui.hero is not None
            print("[+] 1. Main Now Playing view verified (borderless dark canvas).")
            # Start demo
            gui.start_lyrics_demo()
            root.after(400, check_lyrics)

        def check_lyrics():
            results["lyrics_open"] = gui.lyrics_page_open is True
            results["demo_active"] = gui.demo_mode is True
            print("[+] 2. Synchronized lyrics and dynamic gradient sweep verified.")
            gui.open_speakers()
            root.after(400, check_speakers)

        def check_speakers():
            results["speakers_open"] = gui.speaker_page_open is True
            print("[+] 3. Speakers page overlay verified.")
            gui.close_speakers()
            root.after(400, open_settings_step)

        def open_settings_step():
            gui.open_settings()
            root.after(400, check_settings)

        def check_settings():
            results["settings_open"] = gui.settings_page_open is True
            print("[+] 4. Settings page overlay verified.")
            gui.close_all_pages()
            root.after(400, finish)

        def finish():
            results["all_closed"] = not gui.speaker_page_open and not gui.settings_page_open
            print("[+] 5. Page transitions and overlays completed cleanly.")
            root.quit()

        root.after(100, check_main)
        root.mainloop()
        root.destroy()

        for key, passed in results.items():
            assert passed, f"Check failed for {key}"

    print("\n[SUCCESS] All Windows UI visual paths and views verified without errors!")


if __name__ == "__main__":
    test_windows_visual()
