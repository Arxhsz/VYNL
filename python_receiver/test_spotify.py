"""Spotify Connect integration tests. All HTTP goes through a fake; no real API calls."""
import errno
import hashlib
import base64
import http.server
import json
import os
import stat
import tempfile
import threading
import time
import unittest
import urllib.parse
import urllib.request
from unittest import mock

from vynl.integrations import spotify as sp
from vynl.integrations.spotify import (SpotifyConnect, SpotifyError, SpotifyResult,
                                       clamp_position_ms, clean_title)


class FakeHttp:
    """Scripted stand-in for spotify._http_request."""

    def __init__(self, routes=None):
        self.calls = []
        self.routes = routes or []   # list of (method, url-substring, responder)

    def add(self, method, fragment, *responses):
        queue = list(responses)
        self.routes.append((method, fragment, queue))

    def __call__(self, method, url, headers=None, body=None, timeout=10):
        self.calls.append((method, url, dict(headers or {}), body))
        for route_method, fragment, queue in self.routes:
            if route_method == method and fragment in url:
                response = queue[0] if len(queue) == 1 else queue.pop(0)
                if isinstance(response, Exception):
                    raise response
                status, payload, *rest = response
                headers_out = rest[0] if rest else {}
                if isinstance(payload, (dict, list)):
                    payload = json.dumps(payload).encode()
                return status, headers_out, payload or b""
        raise AssertionError(f"unexpected request {method} {url}")

    def paths(self):
        return [(m, urllib.parse.urlparse(u).path + ("?" + urllib.parse.urlparse(u).query
                                                     if urllib.parse.urlparse(u).query else ""))
                for m, u, _h, _b in self.calls]


MAC = {"id": "mac", "name": "Studio Mac", "type": "Computer", "volume_percent": 64,
       "supports_volume": True, "is_active": False, "is_restricted": False}
TRACK = {"uri": "spotify:track:abc", "name": "Wish You Were Here - 2011 Remaster",
         "duration_ms": 200000, "artists": [{"name": "Pink Floyd"}]}


class SpotifyTestBase(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.folder.name, "spotify.json")
        self.http = FakeHttp()
        patches = [mock.patch.object(sp, "_http_request", self.http),
                   mock.patch.object(sp.time, "sleep"),
                   mock.patch.object(sp, "_open_browser", lambda _url: False),
                   mock.patch.object(sp, "_machine_name_key", lambda: "studiomac")]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)
        self.addCleanup(self.folder.cleanup)

    def client(self, **data):
        base = {"client_id": "cid", "access_token": "AT1", "refresh_token": "RT1",
                "expires_at": time.time() + 3600}
        base.update(data)
        with open(self.path, "w", encoding="utf-8") as handle:
            json.dump({k: v for k, v in base.items() if v is not None}, handle)
        os.chmod(self.path, 0o600)
        return SpotifyConnect(self.path)

    def saved(self):
        with open(self.path, encoding="utf-8") as handle:
            return json.load(handle)


class AuthorizationTests(SpotifyTestBase):
    def test_pkce_challenge_is_s256_of_verifier(self):
        verifier = "v" * 64
        expected = base64.urlsafe_b64encode(
            hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        self.assertEqual(SpotifyConnect._pkce_challenge(verifier), expected)

    def test_callback_state_mismatch_is_rejected(self):
        parsed = sp._parse_callback("/callback?code=x&state=evil", "good")
        self.assertNotIn("code", parsed)
        self.assertIn("state mismatch", parsed["error"])

    def test_callback_cancel_and_unrelated_paths(self):
        self.assertIn("cancelled",
                      sp._parse_callback("/callback?error=access_denied&state=s", "s")["error"])
        self.assertIsNone(sp._parse_callback("/favicon.ico", "s"))
        self.assertEqual(sp._parse_callback("/callback?code=c&state=s", "s"), {"code": "c"})

    def _run_flow(self, make_query):
        spotify = self.client(access_token=None, refresh_token=None, expires_at=None)
        captured = {}

        def bind(handler):
            server = http.server.HTTPServer(("127.0.0.1", 0), handler)
            captured["port"] = server.server_port
            return server

        def browser(url):
            params = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
            captured["params"] = params
            query = make_query(params["state"][0])

            def hit():
                try:
                    urllib.request.urlopen(
                        f"http://127.0.0.1:{captured['port']}/callback?{query}", timeout=5)
                except Exception:
                    pass
            threading.Thread(target=hit, daemon=True).start()
            return True

        self.http.add("POST", "/api/token",
                      (200, {"access_token": "NEW", "refresh_token": "RTNEW",
                             "expires_in": 3600}))
        with mock.patch.object(sp, "_bind_callback_server", bind), \
                mock.patch.object(sp, "_open_browser", browser):
            result = spotify.authorize(timeout=5)
        return spotify, result, captured

    def test_full_pkce_flow_exchanges_code_with_verifier(self):
        spotify, result, captured = self._run_flow(
            lambda state: urllib.parse.urlencode({"code": "CODE", "state": state}))
        self.assertTrue(result, result.reason)
        self.assertEqual(captured["params"]["code_challenge_method"], ["S256"])
        body = urllib.parse.parse_qs(self.http.calls[-1][3].decode())
        self.assertEqual(body["code"], ["CODE"])
        self.assertEqual(SpotifyConnect._pkce_challenge(body["code_verifier"][0]),
                         captured["params"]["code_challenge"][0])
        self.assertEqual(self.saved()["refresh_token"], "RTNEW")

    def test_flow_with_wrong_state_never_exchanges(self):
        _spotify, result, _ = self._run_flow(
            lambda _state: urllib.parse.urlencode({"code": "CODE", "state": "forged"}))
        self.assertFalse(result)
        self.assertIn("state mismatch", result.reason)
        self.assertEqual(self.http.calls, [])

    def test_port_in_use_and_browser_failure_return_reasons(self):
        spotify = self.client(access_token=None, refresh_token=None)

        def busy(_handler):
            raise OSError(errno.EADDRINUSE, "in use")
        with mock.patch.object(sp, "_bind_callback_server", busy):
            result = spotify.authorize()
        self.assertFalse(result)
        self.assertIn("8765", result.reason)

        with mock.patch.object(sp, "_bind_callback_server",
                               lambda h: http.server.HTTPServer(("127.0.0.1", 0), h)):
            result = spotify.authorize()
        self.assertFalse(result)
        self.assertIn("browser", result.reason)

    def test_unconfigured_connect_never_raises(self):
        spotify = SpotifyConnect(os.path.join(self.folder.name, "missing.json"))
        self.assertFalse(spotify.configured)
        result = spotify.connect()
        self.assertFalse(result)
        self.assertIn("incomplete", result.reason)


class TokenTests(SpotifyTestBase):
    def test_token_within_skew_is_refreshed_and_rotation_persisted(self):
        spotify = self.client(expires_at=time.time() + 30)
        self.http.add("POST", "/api/token",
                      (200, {"access_token": "AT2", "refresh_token": "RT2", "expires_in": 3600}))
        self.assertEqual(spotify._access_token(interactive=False), "AT2")
        saved = self.saved()
        self.assertEqual((saved["access_token"], saved["refresh_token"]), ("AT2", "RT2"))
        body = urllib.parse.parse_qs(self.http.calls[0][3].decode())
        self.assertEqual(body["grant_type"], ["refresh_token"])

    def test_refresh_without_rotation_keeps_old_refresh_token(self):
        spotify = self.client(expires_at=0)
        self.http.add("POST", "/api/token", (200, {"access_token": "AT2", "expires_in": 3600}))
        spotify._access_token(interactive=False)
        self.assertEqual(self.saved()["refresh_token"], "RT1")

    def test_revoked_refresh_clears_tokens_and_requires_sign_in(self):
        spotify = self.client(expires_at=0)
        self.http.add("POST", "/api/token", (400, {"error": "invalid_grant"}))
        result = spotify.sync_match("Song", "Artist", 10)
        self.assertFalse(result)
        saved = self.saved()
        self.assertEqual(saved.get("client_id"), "cid")
        self.assertNotIn("refresh_token", saved)
        self.assertNotIn("access_token", saved)
        self.assertFalse(spotify.authorized)

    def test_network_failure_during_refresh_keeps_tokens(self):
        spotify = self.client(expires_at=0)
        self.http.add("POST", "/api/token", OSError("offline"))
        with self.assertRaises(SpotifyError):
            spotify._access_token(interactive=False)
        self.assertEqual(self.saved()["refresh_token"], "RT1")

    def test_401_refreshes_once_and_retries(self):
        spotify = self.client()
        self.http.add("GET", "/me/player/devices",
                      (401, {"error": {"message": "expired"}}), (200, {"devices": [MAC]}))
        self.http.add("POST", "/api/token", (200, {"access_token": "AT2", "expires_in": 3600}))
        self.assertEqual(spotify.preferred_device(computer_only=True)["id"], "mac")
        auth = [h.get("Authorization") for m, _u, h, _b in self.http.calls if m == "GET"]
        self.assertEqual(auth, ["Bearer AT1", "Bearer AT2"])

    def test_second_401_does_not_loop(self):
        spotify = self.client()
        self.http.add("GET", "/me/player/devices", (401, b""))
        self.http.add("POST", "/api/token", (200, {"access_token": "AT2", "expires_in": 3600}))
        self.assertIsNone(spotify.preferred_device())
        self.assertEqual(len([c for c in self.http.calls if c[0] == "GET"]), 2)

    def test_token_file_is_written_atomically_with_owner_only_perms(self):
        spotify = self.client()
        os.chmod(self.path, 0o644)
        SpotifyConnect(self.path)   # loading repairs loose permissions
        self.assertEqual(stat.S_IMODE(os.stat(self.path).st_mode), 0o600)
        spotify.data["access_token"] = "AT9"
        spotify._save()
        self.assertEqual(stat.S_IMODE(os.stat(self.path).st_mode), 0o600)
        self.assertEqual([n for n in os.listdir(self.folder.name) if n.endswith(".tmp")], [])


class ApiTests(SpotifyTestBase):
    def test_429_honors_short_retry_after(self):
        spotify = self.client()
        self.http.add("GET", "/me/player/devices",
                      (429, b"", {"Retry-After": "2"}), (200, {"devices": [MAC]}))
        self.assertEqual(spotify.preferred_device()["id"], "mac")
        sp.time.sleep.assert_called_with(2.0)

    def test_429_with_long_retry_after_fails_fast_and_backs_off(self):
        spotify = self.client()
        self.http.add("GET", "/me/player/devices", (429, b"", {"Retry-After": "120"}))
        with self.assertRaises(SpotifyError) as caught:
            spotify._api("GET", "/me/player/devices")
        self.assertIn("rate limit", str(caught.exception))
        sp.time.sleep.assert_not_called()
        count = len(self.http.calls)
        with self.assertRaises(SpotifyError):
            spotify._api("GET", "/me/player/devices")
        self.assertEqual(len(self.http.calls), count)   # cooldown short-circuits

    def test_204_and_empty_bodies_return_none(self):
        spotify = self.client()
        self.http.add("PUT", "/me/player/pause", (204, b""))
        self.http.add("GET", "/me/player", (200, b"   "))
        self.assertIsNone(spotify._api("PUT", "/me/player/pause"))
        self.assertIsNone(spotify._api("GET", "/me/player"))

    def test_no_device_is_a_reason_not_an_exception(self):
        spotify = self.client()
        self.http.add("GET", "/search", (200, {"tracks": {"items": [TRACK]}}))
        self.http.add("GET", "/me/player/devices", (200, {"devices": []}))
        result = spotify.sync_match("Wish You Were Here", "Pink Floyd", 5)
        self.assertFalse(result)
        self.assertTrue(result.skipped)
        self.assertIn("Open Spotify", result.reason)
        with self.assertRaises(SpotifyError):     # legacy tuple unpack surfaces reason
            _device, _duration = result

    def test_prefers_this_macs_computer_device(self):
        spotify = self.client()
        other = dict(MAC, id="laptop", name="Other Laptop", is_active=True)
        phone = dict(MAC, id="phone", name="Phone", type="Smartphone", is_active=True)
        self.http.add("GET", "/me/player/devices", (200, {"devices": [phone, other, MAC]}))
        self.assertEqual(spotify.preferred_device(computer_only=True)["id"], "mac")


class MatchingTests(SpotifyTestBase):
    def test_clean_title_strips_version_decoration(self):
        for raw in ("Wish You Were Here - 2011 Remaster", "Wish You Were Here (Remastered)",
                    "Wish You Were Here [Live]", "Wish You Were Here (feat. Someone)",
                    "Wish You Were Here - Live at Wembley"):
            self.assertEqual(clean_title(raw), "wish you were here", raw)

    def test_picks_best_scoring_match(self):
        spotify = self.client()
        live = dict(TRACK, uri="spotify:track:live", name="Wish You Were Here - Live")
        cover = dict(TRACK, uri="spotify:track:cover", artists=[{"name": "Tribute Band"}])
        self.http.add("GET", "/search", (200, {"tracks": {"items": [cover, live, TRACK]}}))
        self.assertEqual(spotify.find_track_uri("Wish You Were Here", "Pink Floyd"),
                         "spotify:track:abc")

    def test_returns_none_below_threshold(self):
        spotify = self.client()
        wrong = dict(TRACK, name="Shine On You Crazy Diamond")
        self.http.add("GET", "/search", (200, {"tracks": {"items": [wrong]}}))
        self.assertIsNone(spotify.find_track("Wish You Were Here", "Pink Floyd"))
        wrong_artist = dict(TRACK, artists=[{"name": "Somebody Else Entirely"}])
        self.http.routes.clear()
        self.http.add("GET", "/search", (200, {"tracks": {"items": [wrong_artist]}}))
        self.assertIsNone(spotify.find_track("Wish You Were Here", "Pink Floyd"))

    def test_position_clamped_to_duration(self):
        self.assertEqual(clamp_position_ms(500, 200000), 199000)
        self.assertEqual(clamp_position_ms(-3, 200000), 0)
        self.assertEqual(clamp_position_ms(float("nan"), 200000), 0)
        self.assertEqual(clamp_position_ms(12.5, None), 12500)


class PulseTests(SpotifyTestBase):
    def setUp(self):
        super().setUp()
        self.http.add("GET", "/search", (200, {"tracks": {"items": [TRACK]}}))

    def test_pulse_mutes_plays_pauses_and_restores_clamped_position(self):
        spotify = self.client()
        self.http.add("GET", "/me/player/devices", (200, {"devices": [MAC]}))
        self.http.add("PUT", "/me/player", (204, b""))
        result = spotify.sync_match("Wish You Were Here", "Pink Floyd", 999)
        self.assertTrue(result, result.reason)
        self.assertEqual(tuple(result), ("Studio Mac", 200000))
        puts = [(u, b) for m, u, _h, b in self.http.calls if m == "PUT"]
        self.assertIn("volume_percent=0", puts[0][0])
        self.assertEqual(json.loads(puts[1][1])["position_ms"], 199000)
        self.assertIn("/pause", puts[2][0])
        self.assertIn("volume_percent=64", puts[3][0])

    def test_volume_restored_and_paused_when_play_raises(self):
        spotify = self.client()
        self.http.add("GET", "/me/player/devices", (200, {"devices": [MAC]}))
        self.http.add("PUT", "/me/player/play", OSError("network dropped"))
        self.http.add("PUT", "/me/player", (204, b""))
        result = spotify.sync_match("Wish You Were Here", "Pink Floyd", 30)
        self.assertFalse(result)
        puts = [u for m, u, _h, _b in self.http.calls if m == "PUT"]
        self.assertTrue(any("/pause" in u for u in puts))
        self.assertIn("volume_percent=64", puts[-1])

    def test_volume_restore_is_retried(self):
        spotify = self.client()
        self.http.add("GET", "/me/player/devices", (200, {"devices": [MAC]}))
        self.http.add("PUT", "volume_percent=64", (500, b""), (204, b""))
        self.http.add("PUT", "/me/player", (204, b""))
        self.assertTrue(spotify.sync_match("Wish You Were Here", "Pink Floyd", 30))
        restores = [u for m, u, _h, _b in self.http.calls if "volume_percent=64" in u]
        self.assertEqual(len(restores), 2)

    def test_skips_when_user_is_playing_other_content(self):
        spotify = self.client()
        phone = dict(MAC, id="phone", name="Phone", type="Smartphone", is_active=True)
        self.http.add("GET", "/me/player/devices", (200, {"devices": [phone, MAC]}))
        self.http.add("GET", "/me/player", (200, {
            "is_playing": True, "device": {"name": "Phone"},
            "item": {"uri": "spotify:track:podcast"}}))
        result = spotify.sync_match("Wish You Were Here", "Pink Floyd", 30)
        self.assertFalse(result)
        self.assertTrue(result.skipped)
        self.assertIn("something else", result.reason)
        self.assertFalse([c for c in self.http.calls if c[0] == "PUT"])

    def test_paused_active_device_does_not_block_sync(self):
        spotify = self.client()
        self.http.add("GET", "/me/player/devices",
                      (200, {"devices": [dict(MAC, is_active=True)]}))
        self.http.add("GET", "/me/player", (200, {"is_playing": False}))
        self.http.add("PUT", "/me/player", (204, b""))
        self.assertTrue(spotify.sync_match("Wish You Were Here", "Pink Floyd", 30))

    def test_unknown_volume_never_mutes(self):
        spotify = self.client()
        self.http.add("GET", "/me/player/devices",
                      (200, {"devices": [dict(MAC, volume_percent=None)]}))
        result = spotify.sync_match("Wish You Were Here", "Pink Floyd", 30)
        self.assertFalse(result)
        self.assertFalse([c for c in self.http.calls if c[0] == "PUT"])

    def test_no_match_never_touches_player(self):
        spotify = self.client()
        self.http.routes.clear()
        self.http.add("GET", "/search", (200, {"tracks": {"items": []}}))
        result = spotify.pulse_match("Unknown Song", "Nobody", 30)
        self.assertFalse(result)
        self.assertTrue(all("/search" in c[1] for c in self.http.calls))

    def test_worker_call_without_sign_in_does_not_open_browser(self):
        spotify = self.client(access_token=None, refresh_token=None, expires_at=None)
        with mock.patch.object(sp, "_open_browser") as browser:
            result = spotify.sync_match("Wish You Were Here", "Pink Floyd", 30)
        self.assertFalse(result)
        browser.assert_not_called()

    def test_tokens_never_appear_in_reasons(self):
        spotify = self.client()
        self.http.add("GET", "/me/player/devices", (200, {"devices": [MAC]}))
        self.http.add("PUT", "/me/player", (403, b""))
        result = spotify.sync_match("Wish You Were Here", "Pink Floyd", 30)
        self.assertNotIn("AT1", result.reason + repr(result))


if __name__ == "__main__":
    unittest.main()
