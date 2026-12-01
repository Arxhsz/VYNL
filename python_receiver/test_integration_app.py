"""End-to-end: the real VynlGui (Tk root, withdrawn) against the in-process fake
VYNL device (UDP v1/v2 + HTTP) from test_core_fake_device.

One scenario test, in order: discovery -> pairing through the Settings pairing
flow -> stream start with the bearer -> speaker list publish + OLED selection
applied once -> now playing -> Spotify skip/error display -> device reboot ->
ACK silence and rediscovery -> device IP change -> close() under 3 s with no
lingering non-daemon threads.

PortAudio is replaced by a paced fake stream (silent, deterministic) and Shazam
by a stub, so the test never plays audio or touches the internet. Settings and
pairing files go to a temporary directory. Skips when Tk has no display.
"""
import os
import socket
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

from test_core_fake_device import FakeDevice
from vynl.core import crypto
from vynl.core import receiver as receiver_module
from vynl.core.connection_state import ConnectionState as CS
from vynl.core.protocol import CHANNELS, FRAMES
from vynl.integrations.spotify import SpotifyResult
from vynl.settings import DEFAULT_SETTINGS


def free_udp_port():
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.bind(("0.0.0.0", 0))
        return sock.getsockname()[1]


def lan_ipv4():
    """A non-loopback local IPv4 (no packets are sent), or None."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.connect(("192.0.2.1", 9))
        ip = sock.getsockname()[0]
    except OSError:
        return None
    finally:
        sock.close()
    return None if ip.startswith("127.") or ip == "0.0.0.0" else ip


class FakeOutputStream:
    """Stands in for sounddevice.RawOutputStream: calls the callback every 5 ms."""

    def __init__(self, callback):
        self.callback = callback
        self.halt = threading.Event()
        self.thread = None
        self.stopped = self.closed = False
        self.errors = []

    def start(self):
        self.thread = threading.Thread(target=self._run, name="fake-portaudio", daemon=True)
        self.thread.start()

    def _run(self):
        buffer = bytearray(FRAMES * CHANNELS * 2)
        deadline = time.monotonic()
        while not self.halt.is_set():
            try:
                self.callback(buffer, FRAMES, None, None)
            except Exception as exc:  # surfaced by the test
                self.errors.append(exc)
                return
            deadline += 0.005
            delay = deadline - time.monotonic()
            if delay > 0:
                self.halt.wait(delay)
            elif delay < -0.1:
                deadline = time.monotonic()

    def stop(self):
        self.stopped = True
        self.halt.set()
        if self.thread is not None:
            self.thread.join(1)

    def close(self):
        self.closed = True


def subsequence(items, expected):
    iterator = iter(items)
    return all(any(item == want for item in iterator) for want in expected)


class AppIntegrationTest(unittest.TestCase):
    def setUp(self):
        try:
            import tkinter as tk
            self.root = tk.Tk()
        except Exception as exc:  # TclError: no display / no window server
            self.skipTest(f"Tk display unavailable: {exc}")
        self.root.withdraw()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.pairing_path = os.path.join(self.tmp.name, "pairing.json")
        patches = [
            mock.patch("vynl.core.pairing.default_pairing_path", return_value=self.pairing_path),
            mock.patch("vynl.ui.app.load_app_settings", return_value=dict(DEFAULT_SETTINGS)),
            mock.patch("vynl.ui.settings_page.save_app_settings"),
            mock.patch("vynl.settings.save_app_settings"),
            mock.patch("vynl.ui.app.enrich_track", return_value={}),
        ]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)
        self.device = FakeDevice(stream_requested=False)
        self.device.drop_acks = True   # VYNL "powers on" after the app starts
        self.device.start()
        self.addCleanup(self.device.close)
        http = self.device.start_http()
        self.http_port = int(http.rsplit(":", 1)[1])

    def pump(self, predicate, timeout):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            self.root.update()
            if predicate():
                return True
            time.sleep(0.01)
        self.root.update()
        return predicate()

    def make_gui(self):
        from vynl.ui.app import VynlGui
        states, events = [], []
        test = self

        class AppUnderTest(VynlGui):
            device_port = self.device.port
            device_http_port = self.http_port
            reopens = 0

            def _new_output_stream(self):
                self.fake_stream = FakeOutputStream(self.callback)
                return self.fake_stream

            def reopen_output_stream(self, refresh_devices=True):
                type(self).reopens += 1
                return "Test Output"

            def _recognize_once(self, pcm):
                return None

            def _engine_state_changed(self, old, new):
                states.append(new)
                super()._engine_state_changed(old, new)

            def _engine_event(self, kind, value):
                events.append((kind, value))
                super()._engine_event(kind, value)

        port = free_udp_port()
        gui = AppUnderTest(self.root, None, "127.0.0.1", port)
        test.states, test.events = states, events
        return gui

    def status(self, gui):
        return gui.hero.itemcget(gui.status, "text")

    def bearer_requests(self, path, bearer):
        return [r for r in self.device.http_requests
                if r[1] == path and r[2] == "Bearer " + bearer]

    def test_end_to_end_with_fake_device(self):
        device = self.device
        gui = self.make_gui()
        closed = False
        try:
            # ---- 1. open-mode discovery: discovering -> connected (VYNL appears later)
            self.assertTrue(self.pump(lambda: gui.conn_state == CS.DISCOVERING, 3), self.states)
            self.assertTrue(self.pump(lambda: "Looking for VYNL" in self.status(gui), 1))
            device.drop_acks = False
            self.assertTrue(self.pump(lambda: gui.conn_state == CS.CONNECTED, 6),
                            f"not connected: {self.states}")
            self.assertTrue(subsequence(self.states, [CS.DISCOVERING, CS.CONNECTED]), self.states)
            self.assertTrue(self.pump(lambda: "Connected to VYNL" in self.status(gui), 1),
                            self.status(gui))
            self.assertEqual(gui.peer_ip, "127.0.0.1")

            # ---- 2. pairing through the Settings pairing flow
            device.open_window()
            gui.open_settings()
            self.assertTrue(self.pump(lambda: not gui.page_animating, 3))
            gui.open_pairing()
            self.assertEqual(gui.pairing_step, "intro")
            gui._pairing_primary()   # START PAIRING
            self.assertTrue(self.pump(lambda: gui.pairing_step == "enter_code", 10),
                            f"pairing step {gui.pairing_step}: {gui.pairing_message}")
            code = f"{device.pairing['sas']:06d}"
            for digit in code:   # same handler as typed digits; auto-submits at 6
                gui.pairing_type(digit)
            self.assertTrue(self.pump(lambda: gui.pairing_step == "awaiting_button", 5))
            self.assertIn("Press the knob on VYNL",
                          gui.hero.itemcget(gui.pairing_body, "text"))
            self.assertTrue(device.press_knob())
            self.assertTrue(self.pump(lambda: gui.pairing_step == "paired", 5),
                            gui.pairing_message)
            key = next(iter(device.records.values()))
            bearer = crypto.derive_bearer(key)
            self.assertEqual(gui.pairing_record.fingerprint, crypto.fingerprint(key))
            self.assertTrue(os.path.exists(self.pairing_path))
            self.assertIn(crypto.fingerprint(key), gui.hero.itemcget(gui.pairing_body, "text"))
            gui._pairing_primary()   # DONE
            self.assertIsNone(gui.pairing_step)
            self.assertTrue(self.pump(lambda: gui.receiver_snapshot()["auth"] == "paired"
                                      and gui.conn_state == CS.CONNECTED, 6), self.states)

            # Copy Home Assistant token: clipboard only, never on screen.
            with mock.patch.object(self.root, "clipboard_clear"), \
                    mock.patch.object(self.root, "clipboard_append") as append:
                gui.copy_home_assistant_token()
            append.assert_called_once_with(bearer)
            texts = [gui.hero.itemcget(item, "text") for item in gui.hero.find_all()
                     if gui.hero.type(item) == "text"]
            self.assertFalse([t for t in texts if bearer in t])
            self.assertIn(crypto.fingerprint(key), self.status(gui))
            gui.close_settings()
            self.pump(lambda: not gui.page_animating, 3)

            # ---- 3. Play: stream start with the bearer, connected -> buffering -> streaming
            mark = len(self.states)
            gui.toggle_stream()
            self.assertTrue(self.pump(lambda: gui.conn_state == CS.STREAMING, 6), self.states)
            self.assertTrue(self.pump(lambda: gui.ui_streaming, 2))
            self.assertTrue(subsequence(self.states[mark - 1:],
                                        [CS.CONNECTED, CS.BUFFERING, CS.STREAMING]), self.states)
            self.assertTrue(self.bearer_requests("/api/stream/start", bearer))
            self.assertEqual(gui.fake_stream.errors, [])
            packets = gui.jitter.snapshot()["packets"]
            self.pump(lambda: False, 3.0)   # stream for a few seconds
            self.assertEqual(gui.conn_state, CS.STREAMING)
            self.assertGreater(gui.jitter.snapshot()["packets"] - packets, 400)
            self.assertTrue(self.pump(lambda: "STREAMING" in gui.hero.itemcget(gui.metrics, "text"),
                                      1))

            # ---- 4. speakers: list published; OLED selection applied once and reported
            self.assertTrue(self.pump(lambda: device.speakers is not None, 5))
            ids = [entry["id"] for entry in device.speakers["outputs"]]
            self.assertEqual(ids[:2], ["local", "system"])
            self.assertGreaterEqual(device.speakers["rev"], 1)
            self.assertTrue(self.bearer_requests("/api/speakers", bearer))
            calls = []
            real_select = gui.select_output
            gui.select_output = lambda output_id: (calls.append(output_id),
                                                   real_select(output_id))[1]
            request_id = device.select_speaker("system")
            self.assertTrue(self.pump(lambda: device.speaker_results, 5))
            self.assertEqual(device.speaker_results[0]["request_id"], str(request_id))
            self.assertEqual(device.speaker_results[0]["status"], "connected")
            for _ in range(3):   # extra polls must not re-apply the same request
                gui.speakers_poll_due = True
                self.pump(lambda: False, 0.4)
            self.assertEqual(calls, ["system"])
            self.assertEqual(len(device.speaker_results), 1)
            self.assertTrue(self.pump(lambda: device.speakers["active"] == "system", 5))
            unknown = device.select_speaker("cast:doesnotexist")
            self.assertTrue(self.pump(lambda: len(device.speaker_results) == 2, 5))
            self.assertEqual(device.speaker_results[1]["request_id"], str(unknown))
            self.assertEqual(device.speaker_results[1]["status"], "failed")
            self.assertEqual(device.speaker_results[1]["message"], "unknown output")

            # ---- 5. now playing posted with the bearer
            gui.show_match({"title": "Integration Song", "artist": "Fake Device", "artwork": "",
                            "lyrics": [], "duration": 200.0, "position": 30.0,
                            "observed_at": time.monotonic()})
            self.assertTrue(self.pump(lambda: device.now_playing_posts, 5))
            fields, auth = device.now_playing_posts[-1]
            self.assertEqual(auth, "Bearer " + bearer)
            self.assertEqual(fields["title"], "Integration Song")
            self.assertEqual(fields["playing"], "1")
            self.assertIn("position_ms", fields)

            # ---- 6. Spotify: a skip is neutral, a failure is an error
            gui.spotify = mock.Mock()
            gui.spotify.sync_match.return_value = SpotifyResult.failure(
                "Spotify could not find a confident track match", skipped=True)
            gui.spotify_sync = True
            gui.hero.itemconfigure(gui.spotify_button, text="SPOTIFY SYNC  •  ON")
            gui.spotify_play_match("Integration Song", "Fake Device")
            self.assertTrue(self.pump(lambda: "skipped" in self.status(gui), 3), self.status(gui))
            self.assertEqual(self.status(gui), "Spotify Sync skipped • Spotify could not find "
                                               "a confident track match")
            self.assertNotIn("RETRY", gui.hero.itemcget(gui.spotify_button, "text"))
            self.assertTrue(gui.spotify_sync)
            gui.spotify.sync_match.return_value = SpotifyResult.failure("Spotify playback failed")
            gui.spotify_last_track = None
            gui.spotify_play_match("Integration Song", "Fake Device")
            self.assertTrue(self.pump(lambda: "RETRY" in gui.hero.itemcget(
                gui.spotify_button, "text"), 3))
            self.assertEqual(self.status(gui), "Spotify: Spotify playback failed")
            gui.spotify_sync = False

            # ---- 7. device reboot: reconnecting -> streaming without restart
            mark = len(self.states)
            device.drop_acks, device.send_audio = True, False
            self.assertTrue(self.pump(lambda: gui.conn_state == CS.RECONNECTING, 6), self.states)
            self.assertTrue(self.pump(lambda: "reconnecting" in self.status(gui), 1))
            device.reboot()
            device.drop_acks, device.send_audio = False, True
            self.assertTrue(self.pump(lambda: gui.conn_state == CS.STREAMING, 6), self.states)
            self.assertTrue(subsequence(self.states[mark:], [CS.RECONNECTING, CS.STREAMING]))
            self.assertIn("device_reboot", [kind for kind, _ in self.events])
            self.assertGreaterEqual(gui.receiver_snapshot()["device_reboots"], 1)

            # ---- 8. ACK silence -> peer lost -> rediscovery
            mark_events, mark = len(self.events), len(self.states)
            with mock.patch.object(receiver_module, "PEER_LOST_S", 4.5):
                device.drop_acks, device.send_audio = True, False
                self.assertTrue(self.pump(lambda: gui.conn_state == CS.DISCOVERING, 8),
                                self.states)
                self.assertIsNone(gui.peer_ip)
                self.assertTrue(self.pump(lambda: "Looking for VYNL" in self.status(gui)
                                          or "rediscovering" in self.status(gui), 1))
                device.drop_acks, device.send_audio = False, True
                self.assertTrue(self.pump(lambda: gui.conn_state == CS.STREAMING, 6),
                                self.states)
            kinds = [kind for kind, _ in self.events[mark_events:]]
            self.assertTrue(subsequence(kinds, ["peer_lost", "peer_found"]), kinds)
            self.assertTrue(subsequence(self.states[mark:],
                                        [CS.RECONNECTING, CS.DISCOVERING, CS.STREAMING]))

            # ---- 9. device IP change (DHCP): ACK silence, then tagged ACKs from a new IP
            new_ip = lan_ipv4()
            if new_ip is None:
                print("\n  [integration] IP-change step skipped: no non-loopback IPv4",
                      file=sys.stderr)
            else:
                device.drop_acks, device.send_audio = True, False
                self.assertTrue(self.pump(lambda: gui.conn_state == CS.RECONNECTING, 6))
                device.move_to(new_ip)
                gui.receiver_engine.broadcast = new_ip   # where the "network" now finds it
                device.drop_acks, device.send_audio = False, True
                self.assertTrue(self.pump(lambda: gui.peer_ip == new_ip
                                          and gui.conn_state == CS.STREAMING, 8), self.states)
                self.assertIn(("ip_changed", new_ip), self.events)

            # ---- 10. close() is bounded and leaves no non-daemon threads
            stream = gui.fake_stream
            engine_thread = gui.receiver_engine._thread
            started = time.monotonic()
            gui.close()
            closed = True
            elapsed = time.monotonic() - started
            self.assertLess(elapsed, 3.0)
            self.assertTrue(stream.stopped and stream.closed)
            self.assertFalse(engine_thread.is_alive())
            self.assertFalse(gui.pcm_stream.running)
            time.sleep(0.3)
            lingering = [t.name for t in threading.enumerate()
                         if not t.daemon and t is not threading.main_thread()]
            self.assertEqual(lingering, [])
            print(f"\n  [integration] close() took {elapsed:.2f} s; states seen: "
                  f"{' -> '.join(s.value for s in self.states)}", file=sys.stderr)
        finally:
            if not closed:
                try:
                    gui.close()
                except Exception:
                    pass


if __name__ == "__main__":
    unittest.main()
