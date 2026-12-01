#!/usr/bin/env python3
"""VYNL desktop receiver with optional background song recognition."""
import argparse
import asyncio
import base64
import collections
import difflib
import hashlib
import http.server
import io
import json
import math
import os
import queue
import re
import secrets
import select
import socket
import struct
import subprocess
import ssl
import statistics
import tempfile
import threading
import time
import urllib.request
import urllib.parse
import urllib.error
import warnings
import wave
import webbrowser

with warnings.catch_warnings():
    warnings.filterwarnings("ignore", category=DeprecationWarning)
    import audioop

HEADER = struct.Struct("!4sBBBBIIIHH")
HELLO = struct.Struct("!4sBBHI")
RATE, FRAMES, CHANNELS = 48000, 240, 2
BLOCK_MS = FRAMES * 1000 // RATE  # 5 ms
PAYLOAD_BYTES = FRAMES * CHANNELS * 2
SILENCE = bytes(PAYLOAD_BYTES)
MASK = 0xFFFFFFFF
OUTPUT_CEILING = 32000
AUDIO_ACTIVE_RMS = 96
AUDIO_SILENCE_SECONDS = 10.0
CAST_HTTP_PORT = 8766
_DURATION_CACHE = {}
SPOTIFY_REDIRECT_URI = "http://127.0.0.1:8765/callback"
SPOTIFY_SCOPES = "user-read-playback-state user-modify-playback-state"
SPOTIFY_CONFIG = os.path.expanduser("~/Library/Application Support/VYNL/spotify.json")


def distance(a, b):
    """Signed sequence distance, including uint32 wrap."""
    return ((a - b + 0x80000000) & MASK) - 0x80000000


def parse_packet(data):
    if len(data) != HEADER.size + PAYLOAD_BYTES:
        raise ValueError("packet length")
    magic, version, channels, fmt, size, session, seq, rate, frames, flags = HEADER.unpack_from(data)
    if (magic, version, channels, fmt, size, rate, frames, flags) != (
        b"VYNL", 1, CHANNELS, 1, HEADER.size, RATE, FRAMES, 0
    ):
        raise ValueError("unsupported header")
    return session, seq, data[HEADER.size:]


class JitterBuffer:
    """Bounded packet reorder/jitter buffer with silence concealment at playout."""
    def __init__(self, latency_ms=300, capacity_ms=650):
        self.base_target = math.ceil(latency_ms / BLOCK_MS)
        self.target = self.base_target
        self.max_target = math.ceil(450 / BLOCK_MS)
        self.capacity = math.ceil(capacity_ms / BLOCK_MS)
        self.lock = threading.Lock()
        self.pending = {}
        self.session = None
        self.old_sessions = []
        self.expected = None
        self.highest = None
        self.playing = False
        self.last_received = 0.0
        self.packets = 0
        self.concealed = 0
        self.late = 0
        self.reordered = 0
        self.duplicates = 0
        self.resyncs = 0
        self.underflows = 0
        self.callback_misses = 0
        self.trimmed = 0
        self.overruns = 0
        self.drift_corrections = 0
        self.session_restarts = 0
        self.last_good = SILENCE
        self.loss_run = 0
        self.last_underflow = 0.0
        self.last_target_change = 0.0
        self.arrival_first_seq = None
        self.arrival_first_time = 0.0
        self.arrival_last_seq = None
        self.arrival_last_time = 0.0
        self.jitter_ms = 0.0
        self.clock_ppm = 0.0

    def _span(self):
        if self.expected is None or self.highest is None:
            return 0
        return max(0, distance(self.highest, self.expected) + 1)

    def push(self, session, seq, payload, now):
        with self.lock:
            if session != self.session:
                if session in self.old_sessions:
                    self.late += 1
                    return False
                if self.session is not None:
                    self.old_sessions = (self.old_sessions + [self.session])[-8:]
                    self.session_restarts += 1
                self.session = session
                self.pending.clear()
                self.expected = self.highest = None
                self.playing = False
                self.last_good = SILENCE
                self.loss_run = 0
                self.last_received = 0.0
                self.last_underflow = 0.0
                self.arrival_first_seq = self.arrival_last_seq = None
                self.jitter_ms = 0.0
                self.clock_ppm = 0.0
            if self.expected is None:
                self.expected = seq
            delta = distance(seq, self.expected)
            if delta < 0:
                self.late += 1
                return False
            if seq in self.pending:
                self.duplicates += 1
                return False
            if delta >= self.capacity:
                # A discontinuity larger than the bounded window is a new playout epoch.
                self.resyncs += 1
                self.overruns += 1
                self.pending.clear()
                self.expected = seq
                self.highest = None
                self.playing = False
            if self.highest is not None and distance(seq, self.highest) < 0:
                self.reordered += 1
            elif self.highest is None or distance(seq, self.highest) > 0:
                self.highest = seq
            self.pending[seq] = payload
            self.packets += 1
            self.last_received = now
            if self.arrival_first_seq is None:
                self.arrival_first_seq = self.arrival_last_seq = seq
                self.arrival_first_time = self.arrival_last_time = now
            elif self.arrival_last_seq is None or distance(seq, self.arrival_last_seq) > 0:
                advance = distance(seq, self.arrival_last_seq)
                interval = now - self.arrival_last_time
                variation = abs(interval - advance * BLOCK_MS / 1000)
                self.jitter_ms += (variation * 1000 - self.jitter_ms) / 16
                self.arrival_last_seq = seq
                self.arrival_last_time = now
                total_blocks = distance(seq, self.arrival_first_seq)
                elapsed = now - self.arrival_first_time
                if total_blocks >= 1000 and elapsed > 0:
                    measured = total_blocks * BLOCK_MS / 1000
                    self.clock_ppm = (measured / elapsed - 1.0) * 1_000_000
            return True

    def _conceal(self):
        """Fade from the last sample to zero; avoids a hard-edge click."""
        self.loss_run += 1
        if self.last_good is SILENCE or self.loss_run > 1:
            return SILENCE
        left, right = struct.unpack_from("<hh", self.last_good, len(self.last_good) - 4)
        result = bytearray(PAYLOAD_BYTES)
        for frame in range(FRAMES):
            remaining = FRAMES - frame - 1
            struct.pack_into("<hh", result, frame * 4,
                             left * remaining // FRAMES, right * remaining // FRAMES)
        return bytes(result)

    def _fade_in(self, payload):
        if not self.loss_run:
            return payload
        result = bytearray(payload)
        fade_frames = 32
        for frame in range(fade_frames):
            left, right = struct.unpack_from("<hh", payload, frame * 4)
            struct.pack_into("<hh", result, frame * 4,
                             left * frame // fade_frames, right * frame // fade_frames)
        self.loss_run = 0
        return bytes(result)

    def pop(self, now):
        # PortAudio callback must never wait on the network thread.
        # push() only holds this lock for dictionary bookkeeping. A bounded
        # 1 ms wait is safer than deliberately inserting a 5 ms dropout when
        # the network thread happens to overlap the callback by microseconds.
        if not self.lock.acquire(timeout=0.001):
            self.callback_misses += 1
            return self._conceal()
        try:
            if self.last_received and now - self.last_received > 0.75:
                self.pending.clear()
                self.playing = False
                self.expected = self.highest = None
                self.last_good = SILENCE
                self.loss_run = 0
                return SILENCE

            if not self.playing:
                if self._span() < self.target:
                    return SILENCE
                # Start at the oldest buffered packet. Do not discard a normal Wi-Fi burst.
                self.playing = True

            # A normal Wi-Fi burst is retained. Trim only near the hard capacity,
            # which is evidence of persistent clock drift or stalled playout.
            span = self._span()
            if span > self.capacity - 4:
                new_expected = (self.highest - self.target - 4 + 1) & MASK
                stale = [seq for seq in self.pending if distance(seq, new_expected) < 0]
                for seq in stale:
                    del self.pending[seq]
                self.trimmed += len(stale)
                self.overruns += 1
                self.drift_corrections += 1
                self.expected = new_expected

            result = self.pending.pop(self.expected, None)
            self.expected = (self.expected + 1) & MASK
            if result is None:
                # Packet absent at its playout deadline. Conceal exactly one 5 ms block.
                self.concealed += 1
                if not self.pending or self._span() <= 0:
                    self.underflows += 1
                    self.last_underflow = now
                    if self.target < self.max_target:
                        self.target = min(self.max_target, self.target + 4)
                        self.last_target_change = now
                    self.playing = False
                    self.expected = self.highest = None
                return self._conceal()
            result = self._fade_in(result)
            self.last_good = result
            if (self.target > self.base_target and self.last_underflow and
                    now - self.last_underflow > 60 and now - self.last_target_change > 60):
                self.target -= 1
                self.last_target_change = now
            return result
        finally:
            self.lock.release()

    def snapshot(self):
        with self.lock:
            return {
                "packets": self.packets,
                "concealed": self.concealed,
                "late": self.late,
                "reordered": self.reordered,
                "duplicates": self.duplicates,
                "buffer_ms": self._span() * BLOCK_MS,
                "target_ms": self.target * BLOCK_MS,
                "playing": self.playing,
                "resyncs": self.resyncs,
                "underflows": self.underflows,
                "overruns": self.overruns,
                "callback_misses": self.callback_misses,
                "trimmed": self.trimmed,
                "drift_corrections": self.drift_corrections,
                "session_restarts": self.session_restarts,
                "jitter_ms": self.jitter_ms,
                "clock_ppm": self.clock_ppm,
            }

CHANNELS = 2
RECOGNITION_SECONDS = 10
RECOGNITION_BLOCKS = RECOGNITION_SECONDS * 1000 // BLOCK_MS
AUTO_RECOGNITION_INTERVAL = 15
MIN_NEW_RECOGNITION_SECONDS = 8
MIN_NEW_RECOGNITION_BLOCKS = MIN_NEW_RECOGNITION_SECONDS * 1000 // BLOCK_MS


def parse_recognition_result(result):
    """Return a small stable view of Shazam's response dictionary."""
    track = result.get("track") if isinstance(result, dict) else None
    if not isinstance(track, dict):
        return None
    images = track.get("images") or {}
    lyrics = []
    for section in track.get("sections") or []:
        if not isinstance(section, dict) or section.get("type") != "LYRICS":
            continue
        for line in section.get("text") or []:
            if isinstance(line, str) and line.strip():
                lyrics.append(line.strip())
    duration = track.get("duration")
    if not isinstance(duration, (int, float)) or duration <= 0:
        duration = None
    offsets = [match.get("offset") for match in result.get("matches", [])
               if isinstance(match, dict) and isinstance(match.get("offset"), (int, float))]
    match_offset = statistics.median(offsets) if offsets else None
    return {
        "title": track.get("title") or "Unknown title",
        "artist": track.get("subtitle") or "Unknown artist",
        "artwork": images.get("coverarthq") or images.get("coverart") or "",
        "url": track.get("url") or "",
        "duration": duration,
        "lyrics": lyrics,
        # Shazam's offset is the position in the reference recording matching
        # the beginning of our captured query window.
        "match_offset": match_offset,
    }


def normalize_track_text(value):
    """Normalize catalog spelling without merging genuinely different songs."""
    value = (value or "").casefold()
    value = re.sub(r"[\[(].*?(feat\.?|ft\.?|remaster|version|edit).*?[\])]", " ", value)
    value = value.replace("&", " and ")
    return " ".join(re.findall(r"[a-z0-9]+", value))


def track_identity(title, artist):
    return normalize_track_text(title), normalize_track_text(artist)


def _catalog_score(title, artist, candidate_title, candidate_artist):
    wanted_title, wanted_artist = track_identity(title, artist)
    found_title, found_artist = track_identity(candidate_title, candidate_artist)
    title_score = difflib.SequenceMatcher(None, wanted_title, found_title).ratio()
    artist_score = difflib.SequenceMatcher(None, wanted_artist, found_artist).ratio()
    return title_score * .7 + artist_score * .3


def _best_catalog_duration(title, artist, candidates):
    best_score, best_duration = 0.0, None
    for candidate_title, candidate_artist, duration in candidates:
        if not isinstance(duration, (int, float)) or not 30 <= duration <= 1800:
            continue
        score = _catalog_score(title, artist, candidate_title, candidate_artist)
        if score > best_score:
            best_score, best_duration = score, float(duration)
    return best_duration if best_score >= .72 else None


def _read_json(url):
    import certifi
    request = urllib.request.Request(url, headers={"User-Agent": "VYNL/1.0"})
    context = ssl.create_default_context(cafile=certifi.where())
    with urllib.request.urlopen(request, timeout=5, context=context) as response:
        return json.load(response)


def lookup_track_duration(title, artist):
    """Resolve and cache duration using two public catalogs with fuzzy validation."""
    cache_key = track_identity(title, artist)
    if cache_key in _DURATION_CACHE:
        return _DURATION_CACHE[cache_key]

    duration = None
    try:
        query = urllib.parse.urlencode({"term": f"{title} {artist}", "entity": "song", "limit": 15})
        result = _read_json(f"https://itunes.apple.com/search?{query}")
        tracks = result.get("results", []) if isinstance(result, dict) else []
        candidates = [(track.get("trackName"), track.get("artistName"),
                       track.get("trackTimeMillis", 0) / 1000) for track in tracks]
        duration = _best_catalog_duration(title, artist, candidates)
    except Exception:
        pass

    if duration is None:
        try:
            query = urllib.parse.urlencode({"q": f'track:"{title}" artist:"{artist}"', "limit": 15})
            result = _read_json(f"https://api.deezer.com/search?{query}")
            tracks = result.get("data", []) if isinstance(result, dict) else []
            candidates = [(track.get("title"), (track.get("artist") or {}).get("name"),
                           track.get("duration")) for track in tracks]
            duration = _best_catalog_duration(title, artist, candidates)
        except Exception:
            pass

    if duration is None:
        try:
            lyrics = lookup_lyrics(title, artist)
            duration = lyrics.get("duration") if lyrics else None
        except Exception:
            pass

    _DURATION_CACHE[cache_key] = duration
    return duration


_LRC_TIMESTAMP = re.compile(r"\[(\d+):(\d+(?:\.\d+)?)\]\s*(.*)")


def parse_synced_lyrics(value):
    """Parse standard LRC lines into stable (seconds, text) tuples."""
    lines = []
    for raw_line in (value or "").splitlines():
        match = _LRC_TIMESTAMP.match(raw_line.strip())
        if not match:
            continue
        timestamp = int(match.group(1)) * 60 + float(match.group(2))
        text = match.group(3).strip()
        if text:
            lines.append((timestamp, text))
    return sorted(lines)


def _select_lyrics_record(title, artist, records, duration=None):
    """Select the same recording, using duration to reject another song edition."""
    best = None
    best_score = 0.0
    for record in records:
        if not isinstance(record, dict):
            continue
        score = _catalog_score(title, artist, record.get("trackName", ""),
                               record.get("artistName", ""))
        found_duration = record.get("duration")
        if duration and isinstance(found_duration, (int, float)):
            difference = abs(float(found_duration) - float(duration))
            # Timed lyrics from a live, remastered, or extended recording can
            # look correct while drifting badly. Prefer no lyrics to the wrong
            # timeline when a trusted catalogue duration is already known.
            if difference > 6:
                continue
            score += .12 if difference <= 2 else max(-.2, .08 - difference / 100)
        if score > best_score:
            best, best_score = record, score
    return best if best_score >= .72 else None


def lookup_lyrics(title, artist, duration=None):
    """Find the closest LRCLIB record and return timed lyrics when available."""
    query = urllib.parse.urlencode({"track_name": title, "artist_name": artist})
    result = _read_json(f"https://lrclib.net/api/search?{query}")
    records = result if isinstance(result, list) else []
    best = _select_lyrics_record(title, artist, records, duration)
    if best is None:
        return None
    return {
        "duration": float(best["duration"]) if isinstance(best.get("duration"), (int, float)) else None,
        "timed": parse_synced_lyrics(best.get("syncedLyrics")),
        "plain": [line.strip() for line in (best.get("plainLyrics") or "").splitlines()
                  if line.strip()],
    }


async def recognize_file(path):
    import certifi
    from aiohttp_retry import ExponentialRetry
    with warnings.catch_warnings():
        warnings.filterwarnings("ignore", message="Couldn't find ffmpeg or avconv.*")
        from shazamio import Shazam
        from shazamio.client import HTTPClient

    class TrustedHTTPClient(HTTPClient):
        async def request(self, method, url, *args, **kwargs):
            # Python.org macOS builds may not inherit the Keychain trust store.
            kwargs.setdefault("ssl", ssl.create_default_context(cafile=certifi.where()))
            return await super().request(method, url, *args, **kwargs)

    os.environ.setdefault("SSL_CERT_FILE", certifi.where())
    # ShazamIO 0.8.1 creates a request client per recognition and exposes no
    # context-manager/close API; keep the compatibility surface deliberately small.
    retries = ExponentialRetry(attempts=3, max_timeout=8, statuses={429, 500, 502, 503, 504})
    client = TrustedHTTPClient(retry_options=retries)
    return parse_recognition_result(await Shazam(http_client=client).recognize(path))


class SpotifyConnect:
    """Small Spotify PKCE client; tokens stay in the user's Application Support."""

    def __init__(self, config_path=SPOTIFY_CONFIG):
        self.config_path = config_path
        self.data = self._load()

    def _load(self):
        try:
            with open(self.config_path, encoding="utf-8") as handle:
                data = json.load(handle)
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def _save(self):
        folder = os.path.dirname(self.config_path)
        os.makedirs(folder, mode=0o700, exist_ok=True)
        temporary = self.config_path + ".tmp"
        with open(temporary, "w", encoding="utf-8") as handle:
            json.dump(self.data, handle, indent=2)
        os.chmod(temporary, 0o600)
        os.replace(temporary, self.config_path)

    @property
    def configured(self):
        return bool(self.data.get("client_id"))

    @staticmethod
    def _pkce_challenge(verifier):
        digest = hashlib.sha256(verifier.encode("ascii")).digest()
        return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")

    def authorize(self):
        """Run the browser PKCE flow and retain only revocable user tokens."""
        client_id = self.data.get("client_id")
        if not client_id:
            raise RuntimeError("Spotify client ID is not configured")
        verifier = secrets.token_urlsafe(64)
        state = secrets.token_urlsafe(24)
        result = {}

        class Callback(http.server.BaseHTTPRequestHandler):
            def do_GET(inner):
                query = urllib.parse.parse_qs(urllib.parse.urlparse(inner.path).query)
                result.update({key: values[0] for key, values in query.items() if values})
                ok = result.get("state") == state and "code" in result
                body = ("VYNL is connected to Spotify. You can close this window."
                        if ok else "Spotify connection was not completed.").encode()
                inner.send_response(200 if ok else 400)
                inner.send_header("Content-Type", "text/plain; charset=utf-8")
                inner.send_header("Content-Length", str(len(body)))
                inner.end_headers()
                inner.wfile.write(body)

            def log_message(self, _format, *_args):
                return

        params = urllib.parse.urlencode({
            "client_id": client_id,
            "response_type": "code",
            "redirect_uri": SPOTIFY_REDIRECT_URI,
            "scope": SPOTIFY_SCOPES,
            "code_challenge_method": "S256",
            "code_challenge": self._pkce_challenge(verifier),
            "state": state,
        })
        server = http.server.HTTPServer(("127.0.0.1", 8765), Callback)
        server.timeout = 180
        webbrowser.open(f"https://accounts.spotify.com/authorize?{params}")
        server.handle_request()
        server.server_close()
        if result.get("state") != state or not result.get("code"):
            raise RuntimeError(result.get("error") or "Spotify authorization timed out")
        self._exchange_token({
            "client_id": client_id,
            "grant_type": "authorization_code",
            "code": result["code"],
            "redirect_uri": SPOTIFY_REDIRECT_URI,
            "code_verifier": verifier,
        })

    def _exchange_token(self, fields):
        import certifi
        request = urllib.request.Request(
            "https://accounts.spotify.com/api/token",
            data=urllib.parse.urlencode(fields).encode(),
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            method="POST")
        context = ssl.create_default_context(cafile=certifi.where())
        with urllib.request.urlopen(request, timeout=10, context=context) as response:
            token = json.load(response)
        self.data.update({key: value for key, value in token.items()
                          if key in ("access_token", "refresh_token", "scope", "token_type")})
        self.data["expires_at"] = time.time() + int(token.get("expires_in", 3600)) - 60
        self._save()

    def _access_token(self):
        # Authorization may finish in a helper process while the packaged app
        # is already open. Reload before deciding whether another login is needed.
        saved = self._load()
        if saved:
            self.data.update(saved)
        if not self.configured:
            raise RuntimeError("Spotify setup is incomplete")
        if self.data.get("access_token") and time.time() < self.data.get("expires_at", 0):
            return self.data["access_token"]
        refresh = self.data.get("refresh_token")
        if not refresh:
            self.authorize()
            return self.data["access_token"]
        self._exchange_token({
            "client_id": self.data["client_id"],
            "grant_type": "refresh_token",
            "refresh_token": refresh,
        })
        return self.data["access_token"]

    def _api(self, method, path, body=None):
        import certifi
        data = json.dumps(body).encode() if body is not None else None
        request = urllib.request.Request(
            f"https://api.spotify.com/v1{path}", data=data, method=method,
            headers={"Authorization": f"Bearer {self._access_token()}",
                     "Content-Type": "application/json"})
        try:
            context = ssl.create_default_context(cafile=certifi.where())
            with urllib.request.urlopen(request, timeout=10, context=context) as response:
                payload = response.read().strip()
                if not payload:
                    return None
                try:
                    return json.loads(payload)
                except (TypeError, ValueError):
                    # Spotify playback endpoints may return a short, non-JSON
                    # success body through some clients/proxies.
                    return None
        except urllib.error.HTTPError as exc:
            if exc.code == 401 and self.data.pop("access_token", None):
                self.data["expires_at"] = 0
                self._save()
                return self._api(method, path, body)
            try:
                detail = json.load(exc).get("error", {}).get("message")
            except Exception:
                detail = None
            raise RuntimeError(detail or f"Spotify returned HTTP {exc.code}") from exc

    def find_track(self, title, artist):
        query = urllib.parse.urlencode({"q": f'track:"{title}" artist:"{artist}"',
                                        "type": "track", "limit": 5})
        result = self._api("GET", f"/search?{query}") or {}
        items = (result.get("tracks") or {}).get("items") or []
        best = None
        best_score = 0.0
        for item in items:
            artists = ", ".join(a.get("name", "") for a in item.get("artists", []))
            score = _catalog_score(title, artist, item.get("name", ""), artists)
            if score > best_score:
                best, best_score = item, score
        return best if best_score >= .72 else None

    def find_track_uri(self, title, artist):
        track = self.find_track(title, artist)
        return track.get("uri") if track else None

    def preferred_device(self, computer_only=False):
        devices = (self._api("GET", "/me/player/devices") or {}).get("devices") or []
        usable = [device for device in devices if not device.get("is_restricted")]
        if computer_only:
            usable = [device for device in usable
                      if str(device.get("type", "")).casefold() == "computer"
                      and device.get("supports_volume")]
        return next((device for device in usable if device.get("is_active")),
                    usable[0] if usable else None)

    def play_match(self, title, artist, position_seconds=0.0):
        track = self.find_track(title, artist)
        if not track or not track.get("uri"):
            raise RuntimeError("Spotify could not find a confident track match")
        device = self.preferred_device()
        if not device:
            raise RuntimeError("Open Spotify on a speaker or device first")
        device_query = urllib.parse.urlencode({"device_id": device["id"]})
        duration_ms = track.get("duration_ms")
        position_ms = max(0, int(float(position_seconds or 0) * 1000))
        if isinstance(duration_ms, (int, float)):
            position_ms = min(position_ms, max(0, int(duration_ms) - 1000))
        self._api("PUT", f"/me/player/play?{device_query}",
                  {"uris": [track["uri"]], "position_ms": position_ms})
        return device.get("name") or "Spotify device", track.get("duration_ms")

    def pulse_match(self, title, artist, position_seconds=0.0, pulse_seconds=0.35):
        """Silently expose the match to Spotify activity, then pause and restore volume."""
        track = self.find_track(title, artist)
        if not track or not track.get("uri"):
            raise RuntimeError("Spotify could not find a confident track match")
        device = self.preferred_device(computer_only=True)
        if not device:
            raise RuntimeError("Open Spotify on this Mac before enabling Spotify Sync")
        device_query = urllib.parse.urlencode({"device_id": device["id"]})
        original_volume = device.get("volume_percent")
        duration_ms = track.get("duration_ms")
        position_ms = max(0, int(float(position_seconds or 0) * 1000))
        if isinstance(duration_ms, (int, float)):
            position_ms = min(position_ms, max(0, int(duration_ms) - 1000))
        muted = False
        try:
            self._api("PUT", f"/me/player/volume?volume_percent=0&{device_query}")
            muted = True
            # Keep the activity pulse nearly instantaneous while still sending
            # mute first so the catalog copy is not mixed into VYNL playback.
            time.sleep(.10)
            self._api("PUT", f"/me/player/play?{device_query}",
                      {"uris": [track["uri"]], "position_ms": position_ms})
            time.sleep(max(.20, min(.75, float(pulse_seconds))))
        finally:
            try:
                self._api("PUT", f"/me/player/pause?{device_query}")
            finally:
                if muted and isinstance(original_volume, int):
                    time.sleep(.05)
                    self._api("PUT", f"/me/player/volume?volume_percent={original_volume}&{device_query}")
        return device.get("name") or "Spotify on this Mac", duration_ms


class LivePcmStream:
    """Bounded MP3 encoder and HTTP fan-out for Google Cast receivers."""

    def __init__(self, stop_event, port=CAST_HTTP_PORT):
        self.stop_event = stop_event
        self.port = port
        self.lock = threading.Lock()
        self.listeners = set()
        self.server = None
        self.pcm_queue = queue.Queue(maxsize=120)

    def start(self):
        if self.server is not None:
            return
        owner = self

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_GET(inner):
                if urllib.parse.urlparse(inner.path).path != "/vynl.mp3":
                    inner.send_error(404)
                    return
                listener = queue.Queue(maxsize=160)
                with owner.lock:
                    owner.listeners.add(listener)
                try:
                    inner.send_response(200)
                    inner.send_header("Content-Type", "audio/mpeg")
                    inner.send_header("Cache-Control", "no-store, no-cache")
                    inner.send_header("Connection", "close")
                    inner.end_headers()
                    while not owner.stop_event.is_set():
                        try:
                            block = listener.get(timeout=1)
                        except queue.Empty:
                            block = SILENCE
                        inner.wfile.write(block)
                        inner.wfile.flush()
                except (BrokenPipeError, ConnectionResetError, OSError):
                    pass
                finally:
                    with owner.lock:
                        owner.listeners.discard(listener)

            def log_message(self, _format, *_args):
                return

        class Server(http.server.ThreadingHTTPServer):
            daemon_threads = True
            allow_reuse_address = True

        self.server = Server(("0.0.0.0", self.port), Handler)
        threading.Thread(target=self.server.serve_forever, name="vynl-cast-http",
                         daemon=True).start()
        threading.Thread(target=self._encode_loop, name="vynl-cast-mp3",
                         daemon=True).start()

    def _encode_loop(self):
        import lameenc
        encoder = lameenc.Encoder()
        encoder.set_bit_rate(192)
        encoder.set_in_sample_rate(RATE)
        encoder.set_channels(CHANNELS)
        encoder.set_quality(2)
        while not self.stop_event.is_set():
            try:
                pcm = self.pcm_queue.get(timeout=1)
            except queue.Empty:
                continue
            encoded = encoder.encode(pcm)
            if not encoded:
                continue
            with self.lock:
                listeners = tuple(self.listeners)
            for listener in listeners:
                try:
                    listener.put_nowait(encoded)
                except queue.Full:
                    try:
                        listener.get_nowait()
                        listener.put_nowait(encoded)
                    except (queue.Empty, queue.Full):
                        pass

    def publish(self, pcm):
        if self.server is None:
            return
        with self.lock:
            has_listeners = bool(self.listeners)
        if not has_listeners:
            return
        try:
            self.pcm_queue.put_nowait(pcm)
        except queue.Full:
            try:
                self.pcm_queue.get_nowait()
                self.pcm_queue.put_nowait(pcm)
            except (queue.Empty, queue.Full):
                pass

    def close(self):
        if self.server is not None:
            self.server.shutdown()
            self.server.server_close()
            self.server = None


class VynlGui:
    def __init__(self, root, device=None, broadcast="255.255.255.255", port=5004):
        import tkinter as tk

        self.tk = tk
        self.root = root
        self.device = device
        self.broadcast = broadcast
        self.port = port
        self.stop = threading.Event()
        self.identify = threading.Event()
        self.jitter = JitterBuffer(300)
        self.samples = collections.deque(maxlen=RECOGNITION_BLOCKS)
        self.samples_lock = threading.Lock()
        self.sample_blocks = 0
        self.last_recognition_block = 0
        self.messages = queue.Queue()
        self.peer_ip = None
        self.last_match = None
        self.last_match_key = None
        self.photo = None
        self.backdrop_photo = None
        self.surface_photo = None
        self.match_started_at = None
        self.last_displayed_elapsed = 0.0
        self.track_duration = None
        self.hero_backdrop = None
        self.last_board_publish = 0.0
        self.artwork_source = None
        self.hero_resize_pending = False
        self.ui_streaming = False
        self.spotify = SpotifyConnect()
        self.spotify_sync = False
        self.spotify_syncing = False
        self.spotify_last_track = None
        self.lyrics_data = None
        self.lyrics_page_open = False
        self.capture_has_audio = False
        self.last_audio_signal = 0.0
        self.audio_paused_at = None
        self.last_audio_rms = 0
        self.output_gain_db = 6.0
        self.output_gain = 10 ** (self.output_gain_db / 20)
        self.limiter_gain = self.output_gain
        self.pcm_stream = LivePcmStream(self.stop)
        self.speaker_window = None
        self.cast_devices = []
        self.cast_browser = None
        self.active_cast = None
        self.local_output_muted = False
        self.progress_left, self.progress_right = 232, 560
        self.progress_top, self.progress_bottom = 177, 184
        self.colors = {
            "app": "#121212", "panel": "#181818", "panel_hover": "#282828",
            "muted": "#b3b3b3", "text": "#ffffff", "green": "#1ed760",
            "green_active": "#1fdf64", "outline": "#303030",
        }
        self.build()

    def build(self):
        """Build a responsive, album-backed Now Playing surface."""
        tk = self.tk
        root = self.root

        root.title("VYNL Now Playing")
        root.geometry("920x540")
        root.minsize(560, 520)
        root.configure(bg=self.colors["app"])
        root.protocol("WM_DELETE_WINDOW", self.close)
        root.bind("<Key-l>", lambda _event: self.toggle_lyrics_page())
        root.bind("<Key-g>", lambda _event: self.cycle_output_gain())
        root.bind("<Key-s>", lambda _event: self.open_speakers())

        self.hero = tk.Canvas(root, bg=self.colors["app"], highlightthickness=0, cursor="arrow")
        self.hero.pack(fill="both", expand=True)
        self.hero_backdrop_item = self.hero.create_image(0, 0, anchor="nw")
        self.brand = self.hero.create_text(32, 32, text="VYNL", anchor="nw", fill="#ffffff",
                                           font=("Helvetica", 24, "bold"), state="hidden")
        self.connection_badge = self.hero.create_rectangle(0, 0, 0, 0, fill="#24342b", outline="#5b7564")
        self.connection = self.hero.create_text(0, 0, text="● SEARCHING", fill="#9ee6af",
                                                font=("Helvetica", 9, "bold"), state="hidden")
        self.hero.itemconfigure(self.connection_badge, state="hidden")

        self.cover_shadow = self.hero.create_rectangle(0, 0, 0, 0, fill="#07070a", outline="")
        self.cover_placeholder = self.hero.create_rectangle(0, 0, 0, 0, fill="#29282d", outline="#6d6b72")
        self.cover_placeholder_icon = self.hero.create_text(0, 0, text="♪", fill="#d7d5dc",
                                                            font=("Helvetica", 72, "bold"))
        self.hero_cover_window = self.hero.create_image(0, 0, anchor="nw")
        self.now_playing_label = self.hero.create_text(0, 0, text="NOW PLAYING", anchor="w", fill="#d5d1da",
                                                        font=("Helvetica", 10, "bold"))
        self.title = self.hero.create_text(0, 0, text="Waiting for music", anchor="w",
                                           fill="#ffffff", font=("Helvetica", 28, "bold"))
        self.artist = self.hero.create_text(0, 0, text="Start the stream from VYNL", anchor="w",
                                            fill="#d7d2dc", font=("Helvetica", 14))
        self.progress_track = self.hero.create_rectangle(0, 0, 0, 0, fill="#9d98a3", outline="")
        self.progress_fill = self.hero.create_rectangle(0, 0, 0, 0, fill="#ffffff", outline="")
        self.elapsed_text = self.hero.create_text(0, 0, text="0:00", anchor="w",
                                                  fill="#eeebf2", font=("Menlo", 9))
        self.progress_text = self.hero.create_text(0, 0, text="--:--", anchor="e",
                                                    fill="#eeebf2", font=("Menlo", 9))

        self.control_items = {}
        self._create_control("start", "▶", "PLAY", lambda: self.command("start"))
        self._create_control("stop", "■", "STOP", lambda: self.command("stop"))
        self._create_control("identify", "✦", "IDENTIFY", lambda: self.command("identify"))
        self._create_control("lyrics", "≡", "LYRICS", self.toggle_lyrics_page)
        self._create_control("speakers", "◖", "SPEAKERS", self.open_speakers)
        self.auto_identify = True
        self.auto_button = self.hero.create_text(0, 0, text="AUTO IDENTIFY  •  ON", anchor="e",
                                                 fill="#b9f5c7", font=("Helvetica", 9, "bold"),
                                                 tags=("auto-control",))
        self.hero.tag_bind("auto-control", "<Button-1>", lambda _event: self.toggle_auto_identify())
        self.hero.tag_bind("auto-control", "<Enter>", lambda _event: self.hero.configure(cursor="hand2"))
        self.hero.tag_bind("auto-control", "<Leave>", lambda _event: self.hero.configure(cursor="arrow"))
        self.gain_button = self.hero.create_text(0, 0, text="OUTPUT  +6 dB", anchor="e",
                                                 fill="#eeeaf1", font=("Helvetica", 9, "bold"),
                                                 tags=("gain-control",))
        self.hero.tag_bind("gain-control", "<Button-1>", lambda _event: self.cycle_output_gain())
        self.hero.tag_bind("gain-control", "<Enter>", lambda _event: self.hero.configure(cursor="hand2"))
        self.hero.tag_bind("gain-control", "<Leave>", lambda _event: self.hero.configure(cursor="arrow"))
        self.spotify_button = self.hero.create_text(
            0, 0, text="SPOTIFY SYNC  •  OFF", anchor="e", fill="#b8b2bd",
            font=("Helvetica", 9, "bold"), tags=("spotify-control",))
        self.hero.tag_bind("spotify-control", "<Button-1>", lambda _event: self.toggle_spotify_sync())
        self.hero.tag_bind("spotify-control", "<Enter>", lambda _event: self.hero.configure(cursor="hand2"))
        self.hero.tag_bind("spotify-control", "<Leave>", lambda _event: self.hero.configure(cursor="arrow"))
        self.lyrics = self.hero.create_text(0, 0, text="", fill="#f1edf4", justify="center",
                                            font=("Helvetica", 12), state="hidden")
        self.status = self.hero.create_text(0, 0, text="Listening for VYNL…", anchor="w",
                                            fill="#ffffff", font=("Helvetica", 10, "bold"))
        self.metrics = self.hero.create_text(0, 0, text="Receiver ready", anchor="w",
                                             fill="#c2bdc7", font=("Menlo", 9))
        self.lyrics_overlay = self.hero.create_rectangle(0, 0, 0, 0, fill="#141419",
                                                         outline="#5f5b64", width=1,
                                                         state="hidden", tags=("lyrics-page",))
        self.lyrics_heading = self.hero.create_text(0, 0, text="LYRICS", anchor="nw",
                                                    fill="#ffffff", font=("Helvetica", 13, "bold"),
                                                    state="hidden", tags=("lyrics-page",))
        self.lyrics_track = self.hero.create_text(0, 0, text="", anchor="nw", fill="#aaa5af",
                                                  font=("Helvetica", 11), state="hidden",
                                                  tags=("lyrics-page",))
        self.lyric_line_items = [self.hero.create_text(
            0, 0, text="", anchor="w", fill="#8e8994", font=("Helvetica", 16),
            state="hidden", tags=("lyrics-page",)) for _ in range(5)]
        self.lyrics_back = self.hero.create_text(0, 0, text="← NOW PLAYING", anchor="ne",
                                                 fill="#ffffff", font=("Helvetica", 10, "bold"),
                                                 state="hidden", tags=("lyrics-page", "lyrics-back"))
        self.hero.tag_bind("lyrics-back", "<Button-1>", lambda _event: self.toggle_lyrics_page())
        self.hero.tag_bind("lyrics-back", "<Enter>", lambda _event: self.hero.configure(cursor="hand2"))
        self.hero.tag_bind("lyrics-back", "<Leave>", lambda _event: self.hero.configure(cursor="arrow"))
        self.hero.bind("<Configure>", self._on_hero_resize)

        self.stream = self._new_output_stream()
        self.stream.start()
        threading.Thread(target=self.network_loop, name="vynl-network", daemon=True).start()
        threading.Thread(target=self.recognition_loop, name="vynl-recognition", daemon=True).start()
        self.root.after(100, self.poll)

    def _create_control(self, name, symbol, caption, command):
        tag = f"control-{name}"
        circle = self.hero.create_oval(0, 0, 0, 0, fill="#dedbe2", outline="#ffffff",
                                       width=1, tags=(tag,))
        icon = self.hero.create_text(0, 0, text=symbol, fill="#141318",
                                     font=("Helvetica", 17, "bold"), tags=(tag,))
        label = self.hero.create_text(0, 0, text=caption, fill="#ddd8e2",
                                      font=("Helvetica", 8, "bold"), tags=(tag,))
        self.control_items[name] = (circle, icon, label)
        self.hero.tag_bind(tag, "<Button-1>", lambda _event: command())
        self.hero.tag_bind(tag, "<Enter>", lambda _event, n=name: self._control_hover(n, True))
        self.hero.tag_bind(tag, "<Leave>", lambda _event, n=name: self._control_hover(n, False))

    def _control_hover(self, name, hovering):
        circle, _, _ = self.control_items[name]
        if hovering:
            fill = "#ffffff"
        elif name == "start" and self.ui_streaming:
            fill = "#b9f5c7"
        else:
            fill = "#dedbe2"
        self.hero.itemconfigure(circle, fill=fill)
        self.hero.configure(cursor="hand2" if hovering else "arrow")

    def _on_hero_resize(self, _event):
        if not self.hero_resize_pending:
            self.hero_resize_pending = True
            self.root.after_idle(self._layout_hero)

    def _layout_hero(self):
        """Scale the full player without changing its visual hierarchy."""
        self.hero_resize_pending = False
        width = self.hero.winfo_width()
        height = self.hero.winfo_height()
        if width < 100 or height < 100:
            return
        margin = max(14, min(24, width // 36))

        compact = width < 720
        card_top = margin
        card_bottom = height - margin
        if compact:
            cover = min(184, max(132, int((height - 260) * .42)))
            cover_x = (width - cover) // 2
            cover_y = card_top + 30
            text_x = margin + 24
            text_y = cover_y + cover + 34
            right = width - margin - 24
            text_width = right - text_x
            controls_y = min(card_bottom - 68, text_y + 150)
        else:
            cover = min(270, max(200, int((card_bottom - card_top) * .72)))
            cover_x = margin + 34
            cover_y = card_top + (card_bottom - card_top - cover) // 2
            text_x = cover_x + cover + 48
            right = width - margin - 42
            text_width = max(220, right - text_x)
            text_y = cover_y + 28
            controls_y = min(card_bottom - 57, text_y + 205)

        self.hero.coords(self.cover_shadow, cover_x + 7, cover_y + 9,
                         cover_x + cover + 7, cover_y + cover + 9)
        self.hero.coords(self.cover_placeholder, cover_x, cover_y, cover_x + cover, cover_y + cover)
        self.hero.coords(self.cover_placeholder_icon, cover_x + cover / 2, cover_y + cover / 2)
        self.hero.coords(self.hero_cover_window, cover_x, cover_y)
        self.hero.coords(self.now_playing_label, text_x, text_y)
        self.hero.coords(self.title, text_x, text_y + 42)
        self.hero.coords(self.artist, text_x, text_y + 84)
        title_size = max(20, min(34, int(width / 28)))
        self.hero.itemconfigure(self.title, width=text_width,
                                font=("Helvetica", title_size, "bold"))
        self.hero.itemconfigure(self.artist, width=text_width,
                                font=("Helvetica", max(12, title_size // 2)))
        self.progress_left, self.progress_right = text_x, right
        self.progress_top, self.progress_bottom = text_y + 126, text_y + 128
        self.hero.coords(self.progress_track, self.progress_left, self.progress_top,
                         self.progress_right, self.progress_bottom)
        self.hero.coords(self.elapsed_text, self.progress_left, self.progress_bottom + 21)
        self.hero.coords(self.progress_text, self.progress_right, self.progress_bottom + 21)

        control_gap = 58 if compact else 64
        control_start = text_x if not compact else width / 2 - control_gap * 2
        positions = tuple(control_start + control_gap * index for index in range(5))
        for name, x in zip(("start", "stop", "identify", "lyrics", "speakers"), positions):
            circle, icon, label = self.control_items[name]
            self.hero.coords(circle, x - 22, controls_y - 22, x + 22, controls_y + 22)
            self.hero.coords(icon, x, controls_y)
            self.hero.coords(label, x, controls_y + 34)
        self.hero.coords(self.auto_button, right, controls_y + 34)
        self.hero.coords(self.gain_button, right, controls_y)
        self.hero.coords(self.spotify_button, right, controls_y - 24)

        footer_y = card_bottom - 24
        self.hero.coords(self.status, margin + 24, footer_y)
        self.hero.coords(self.metrics, width - margin - 24, footer_y)
        self.hero.itemconfigure(self.metrics, anchor="e")
        if compact:
            self.hero.coords(self.lyrics, width / 2, card_bottom - 64)
            lyrics_width = width - margin * 2 - 48
        else:
            self.hero.coords(self.lyrics, (text_x + right) / 2,
                             min(card_bottom - 62, controls_y + 78))
            lyrics_width = text_width
        self.hero.itemconfigure(self.lyrics, width=max(260, lyrics_width))
        self.card_bounds = (margin, card_top, width - margin, card_bottom)
        overlay_margin = margin + 18
        self.hero.coords(self.lyrics_overlay, overlay_margin, card_top + 18,
                         width - overlay_margin, card_bottom - 18)
        self.hero.coords(self.lyrics_heading, overlay_margin + 28, card_top + 46)
        self.hero.coords(self.lyrics_track, overlay_margin + 28, card_top + 76)
        self.hero.coords(self.lyrics_back, width - overlay_margin - 28, card_top + 50)
        lyric_x = overlay_margin + 28
        lyric_start_y = card_top + 134
        lyric_gap = max(42, min(62, (card_bottom - lyric_start_y - 36) // 5))
        for index, item in enumerate(self.lyric_line_items):
            self.hero.coords(item, lyric_x, lyric_start_y + lyric_gap * index)
            self.hero.itemconfigure(item, width=width - overlay_margin * 2 - 56)
        self._render_artwork(width, height, cover)
        self.update_progress()

    def _render_artwork(self, width, height, cover):
        from PIL import Image, ImageDraw, ImageEnhance, ImageFilter, ImageOps, ImageTk
        if self.artwork_source is None:
            # Neutral smoked glass before recognition. Keep the fallback free
            # of brand colors so it reads like macOS mica, not a gradient skin.
            base = Image.new("RGB", (width, height), "#17191c")
            glow = Image.new("RGBA", (width, height), (0, 0, 0, 0))
            draw = ImageDraw.Draw(glow)
            draw.ellipse((-width // 3, -height // 2, width // 2, height), fill=(108, 112, 120, 44))
            draw.ellipse((width // 2, 0, width + width // 3, height), fill=(72, 78, 86, 34))
            base = Image.alpha_composite(base.convert("RGBA"), glow.filter(ImageFilter.GaussianBlur(80)))
        else:
            base = ImageOps.fit(self.artwork_source, (width, height)).filter(ImageFilter.GaussianBlur(32))
            base = ImageEnhance.Color(base).enhance(.8)
            base = ImageEnhance.Brightness(base).enhance(.48).convert("RGBA")
        shade = Image.new("RGBA", (width, height), (7, 7, 10, 72))
        base = Image.alpha_composite(base, shade)
        glass = Image.new("RGBA", (width, height), (0, 0, 0, 0))
        draw = ImageDraw.Draw(glass)
        for bounds in (self.card_bounds,):
            draw.rounded_rectangle(bounds, radius=26, fill=(28, 27, 34, 150),
                                   outline=(255, 255, 255, 58), width=1)
            inset = (bounds[0] + 1, bounds[1] + 1, bounds[2] - 1, bounds[3] - 1)
            draw.rounded_rectangle(inset, radius=25, outline=(255, 255, 255, 22), width=1)
        base = Image.alpha_composite(base, glass)
        self.backdrop_photo = ImageTk.PhotoImage(base)
        self.hero.itemconfigure(self.hero_backdrop_item, image=self.backdrop_photo)
        if self.artwork_source is not None:
            cover_image = ImageOps.fit(self.artwork_source, (cover, cover))
            self.photo = ImageTk.PhotoImage(cover_image)
            self.hero.itemconfigure(self.hero_cover_window, image=self.photo)
            self.hero.itemconfigure(self.cover_placeholder, state="hidden")
            self.hero.itemconfigure(self.cover_placeholder_icon, state="hidden")

    def callback(self, outdata, frames, timing, status):
        if frames != FRAMES:
            outdata[:] = bytes(len(outdata))
            return
        pcm = self.jitter.pop(time.monotonic())
        output_pcm = self._apply_output_gain(pcm)
        outdata[:] = self._mac_output_pcm(output_pcm)
        self.pcm_stream.publish(output_pcm)
        self._track_signal_level(pcm)
        # Recognition is best-effort and must never delay PortAudio. If its
        # worker is copying the window, skip this 5 ms recognition-only block.
        if self.samples_lock.acquire(blocking=False):
            try:
                self.samples.append(pcm)
                self.sample_blocks += 1
            finally:
                self.samples_lock.release()

    def _new_output_stream(self):
        import sounddevice as sd
        return sd.RawOutputStream(samplerate=RATE, channels=CHANNELS, dtype="int16",
                                  blocksize=FRAMES, latency="high", callback=self.callback)

    def _mac_output_pcm(self, pcm):
        """Mute only the Mac sink while preserving the Cast encoder feed."""
        return bytes(len(pcm)) if self.local_output_muted else pcm

    def _track_signal_level(self, pcm, now=None):
        """Detect sustained digital silence without reacting to musical pauses."""
        now = time.monotonic() if now is None else now
        rms = audioop.rms(pcm, 2)
        self.last_audio_rms = rms
        if rms >= AUDIO_ACTIVE_RMS:
            self.last_audio_signal = now
            if not self.capture_has_audio:
                self.capture_has_audio = True
                self.messages.put(("audio-active", now))
        elif (self.capture_has_audio and self.last_audio_signal and
              now - self.last_audio_signal >= AUDIO_SILENCE_SECONDS):
            self.capture_has_audio = False
            self.messages.put(("audio-silence", now))

    def _apply_output_gain(self, pcm):
        """Boost Mac playback with fast overload protection and slow release."""
        peak = audioop.max(pcm, 2)
        safe_gain = self.output_gain if not peak else min(self.output_gain, OUTPUT_CEILING / peak)
        if safe_gain < self.limiter_gain:
            self.limiter_gain = safe_gain
        else:
            # About a one-second release at 200 callbacks/sec. This avoids
            # audible gain pumping while recovering headroom after a transient.
            self.limiter_gain += (safe_gain - self.limiter_gain) * .005
        return pcm if abs(self.limiter_gain - 1.0) < .001 else audioop.mul(pcm, 2, self.limiter_gain)

    def network_loop(self):
        token = secrets.randbits(32)
        hello = HELLO.pack(b"VYHL", 1, 0, self.port, token)
        peer = None
        next_hello = 0.0
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 1048576)
            sock.bind(("0.0.0.0", self.port))
            sock.setblocking(False)
            while not self.stop.is_set():
                now = time.monotonic()
                if now >= next_hello:
                    destination = self.device or (peer[0] if peer else self.broadcast)
                    try:
                        sock.sendto(hello, (destination, 5004))
                    except OSError as exc:
                        self.messages.put(("status", f"Discovery error: {exc}"))
                    next_hello = now + 0.5
                readable, _, _ = select.select([sock], [], [], 0.05)
                if not readable:
                    continue
                for _ in range(128):
                    try:
                        data, addr = sock.recvfrom(2048)
                    except BlockingIOError:
                        break
                    if len(data) == HELLO.size:
                        magic, version, flags, port, echo = HELLO.unpack(data)
                        if (magic, version, flags, port, echo) == (b"VYOK", 1, 0, self.port, token):
                            peer = addr
                            if self.peer_ip != addr[0]:
                                self.peer_ip = addr[0]
                                self.messages.put(("status", f"VYNL found at {addr[0]} • waiting for stream"))
                        continue
                    if addr != peer:
                        continue
                    try:
                        session, seq, payload = parse_packet(data)
                    except ValueError:
                        continue
                    self.jitter.push(session, seq, payload, time.monotonic())

    def command(self, action):
        if action == "identify":
            self.identify.set()
            self.hero.itemconfigure(self.status, text="Listening for a song match…")
            return
        if not self.peer_ip:
            self.hero.itemconfigure(self.status, text="Receiver has not found VYNL yet")
            return
        endpoint = (f"http://{self.peer_ip}/api/led/purple" if action == "purple"
                    else f"http://{self.peer_ip}/api/stream/{action}")
        self.hero.itemconfigure(self.status, text=f"{'Starting' if action == 'start' else 'Stopping'} stream…")

        def send_control():
            try:
                urllib.request.urlopen(urllib.request.Request(endpoint, method="POST"), timeout=2).read()
                self.messages.put(("control", (action, None)))
            except Exception as exc:
                self.messages.put(("control", (action, str(exc))))
        threading.Thread(target=send_control, name=f"vynl-{action}", daemon=True).start()

    def toggle_auto_identify(self):
        self.auto_identify = not self.auto_identify
        self.hero.itemconfigure(self.auto_button,
                                text=f"AUTO IDENTIFY  •  {'ON' if self.auto_identify else 'OFF'}",
                                fill="#b9f5c7" if self.auto_identify else "#b8b2bd")
        if self.auto_identify:
            self.identify.set()

    def cycle_output_gain(self):
        levels = (0.0, 3.0, 6.0, 9.0)
        index = (levels.index(self.output_gain_db) + 1) % len(levels)
        self.output_gain_db = levels[index]
        self.output_gain = 10 ** (self.output_gain_db / 20)
        self.limiter_gain = min(self.limiter_gain, self.output_gain)
        sign = "+" if self.output_gain_db else ""
        self.hero.itemconfigure(self.gain_button,
                                text=f"OUTPUT  {sign}{self.output_gain_db:.0f} dB")

    def toggle_lyrics_page(self):
        self.lyrics_page_open = not self.lyrics_page_open
        state = "normal" if self.lyrics_page_open else "hidden"
        for item in (self.lyrics_overlay, self.lyrics_heading, self.lyrics_track,
                     self.lyrics_back, *self.lyric_line_items):
            self.hero.itemconfigure(item, state=state)
        if self.lyrics_page_open:
            self.hero.tag_raise("lyrics-page")
            self.update_lyrics_page()

    def update_lyrics_page(self):
        if not self.lyrics_page_open:
            return
        title, artist = self.last_match or ("Waiting for music", "")
        self.hero.itemconfigure(self.lyrics_track, text=f"{title}  •  {artist}".strip(" •"))
        timed = (self.lyrics_data or {}).get("timed") or []
        if timed and self.match_started_at is not None:
            elapsed = self.current_track_position()
            current = max((index for index, line in enumerate(timed) if line[0] <= elapsed),
                          default=0)
            start = max(0, min(current - 2, max(0, len(timed) - 5)))
            visible = timed[start:start + 5]
            for item, (index, line) in zip(self.lyric_line_items,
                                           [(start + i, value) for i, value in enumerate(visible)]):
                active = index == current
                self.hero.itemconfigure(item, text=line[1], fill="#ffffff" if active else "#85818a",
                                        font=("Helvetica", 18 if active else 15,
                                              "bold" if active else "normal"))
            for item in self.lyric_line_items[len(visible):]:
                self.hero.itemconfigure(item, text="")
            return
        plain = (self.lyrics_data or {}).get("plain") or []
        message = plain[:5] if plain else ["Timed lyrics are not available for this recording yet."]
        for index, item in enumerate(self.lyric_line_items):
            self.hero.itemconfigure(item, text=message[index] if index < len(message) else "",
                                    fill="#ffffff" if index == 0 else "#85818a",
                                    font=("Helvetica", 16, "bold" if index == 0 else "normal"))

    def toggle_spotify_sync(self):
        if self.spotify_sync:
            self.spotify_sync = False
            self.spotify_last_track = None
            self.hero.itemconfigure(self.spotify_button, text="SPOTIFY SYNC  •  OFF", fill="#b8b2bd")
            self.hero.itemconfigure(self.status, text="Spotify Sync off • VYNL audio unchanged")
            return
        if self.spotify_syncing:
            return
        if not self.spotify.configured:
            self.hero.itemconfigure(self.status, text="Spotify setup is not complete yet")
            return
        self.spotify_syncing = True
        self.hero.itemconfigure(self.spotify_button, text="SPOTIFY  •  CONNECTING", fill="#d4ced9")

        def connect():
            try:
                self.spotify._access_token()
                self.messages.put(("spotify-ready", None))
            except Exception as exc:
                self.messages.put(("spotify-error", str(exc)))
        threading.Thread(target=connect, name="vynl-spotify-auth", daemon=True).start()

    def open_speakers(self):
        """Open one place for native AirPlay routing and Google Cast speakers."""
        if self.speaker_window is not None and self.speaker_window.winfo_exists():
            self.speaker_window.lift()
            return
        tk = self.tk
        window = tk.Toplevel(self.root)
        self.speaker_window = window
        window.title("VYNL Speakers")
        window.geometry("500x500")
        window.minsize(440, 440)
        window.configure(bg="#111216")
        window.transient(self.root)
        window.bind("<Return>", lambda _event: self.connect_google_speaker())
        window.bind("<Key-r>", lambda _event: self.discover_google_speakers())
        window.bind("<Key-x>", lambda _event: self.stop_google_speaker())
        window.bind("<Escape>", lambda _event: window.destroy())
        tk.Label(window, text="SPEAKERS", bg="#111216", fg="white",
                 font=("Helvetica", 20, "bold")).pack(anchor="w", padx=26, pady=(24, 4))
        tk.Label(window, text="Route VYNL to AirPlay or a Google speaker.",
                 bg="#111216", fg="#aaa6af", font=("Helvetica", 11)).pack(
                     anchor="w", padx=26, pady=(0, 18))

        def action(parent, text, command, accent=False, danger=False):
            normal = "#1ed760" if accent else ("#3a272c" if danger else "#292a30")
            hover = "#1fdf64" if accent else ("#503138" if danger else "#383941")
            foreground = "#09110c" if accent else "#f5f3f7"
            frame = tk.Frame(parent, bg=normal, highlightbackground="#484951",
                             highlightthickness=1, cursor="hand2")
            label = tk.Label(frame, text=text, bg=normal, fg=foreground,
                             font=("Helvetica", 10, "bold"), pady=10, cursor="hand2")
            label.pack(fill="both", expand=True)
            for widget in (frame, label):
                widget.bind("<Button-1>", lambda _event, fn=command: fn())
                widget.bind("<Enter>", lambda _event, f=frame, l=label, c=hover:
                            (f.configure(bg=c), l.configure(bg=c)))
                widget.bind("<Leave>", lambda _event, f=frame, l=label, c=normal:
                            (f.configure(bg=c), l.configure(bg=c)))
            return frame

        airplay_panel = tk.Frame(window, bg="#1b1c21", highlightbackground="#35363d",
                                 highlightthickness=1)
        airplay_panel.pack(fill="x", padx=26)
        tk.Label(airplay_panel, text="AIRPLAY", bg="#1b1c21", fg="#f4f1f6",
                 font=("Helvetica", 10, "bold")).pack(anchor="w", padx=14, pady=(12, 3))
        tk.Label(airplay_panel, text="Choose an output in macOS, then apply it to VYNL.",
                 bg="#1b1c21", fg="#9f9ba5", font=("Helvetica", 9)).pack(
                     anchor="w", padx=14, pady=(0, 10))
        airplay_actions = tk.Frame(airplay_panel, bg="#1b1c21")
        airplay_actions.pack(fill="x", padx=14, pady=(0, 14))
        action(airplay_actions, "CHOOSE OUTPUT", self.open_airplay_settings).pack(
            side="left", fill="x", expand=True)
        action(airplay_actions, "USE SELECTED OUTPUT", self.apply_system_output,
               accent=True).pack(side="left", fill="x", expand=True, padx=(8, 0))
        tk.Label(window, text="Google Cast speakers on this Wi-Fi network",
                 bg="#111216", fg="white", font=("Helvetica", 11, "bold")).pack(
                     anchor="w", padx=26, pady=(20, 8))
        self.cast_list = tk.Listbox(window, height=6, activestyle="none",
                                    bg="#202127", fg="white", selectbackground="#376748",
                                    selectforeground="#ffffff",
                                    highlightthickness=1, highlightbackground="#45424b",
                                    borderwidth=0, font=("Helvetica", 11))
        self.cast_list.pack(fill="both", expand=True, padx=26)
        row = tk.Frame(window, bg="#111216")
        row.pack(fill="x", padx=26, pady=12)
        action(row, "REFRESH", self.discover_google_speakers).pack(
            side="left", fill="x", expand=True)
        action(row, "CAST", self.connect_google_speaker, accent=True).pack(
            side="left", fill="x", expand=True, padx=8)
        action(row, "STOP", self.stop_google_speaker, danger=True).pack(
            side="left", fill="x", expand=True)
        self.speaker_status = tk.StringVar(value="Looking for Google speakers…")
        tk.Label(window, textvariable=self.speaker_status, bg="#111216", fg="#aaa6af",
                 font=("Helvetica", 10), anchor="w").pack(fill="x", padx=26, pady=(0, 18))
        self.discover_google_speakers()

    def open_airplay_settings(self):
        """Use macOS's trusted route chooser so credentials stay outside VYNL."""
        try:
            subprocess.Popen(["open", "x-apple.systempreferences:com.apple.Sound-Settings.extension"],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            self.speaker_status.set("Select AirPlay in Sound, then click Use Selected Output.")
        except OSError as exc:
            self.speaker_status.set(f"Could not open Sound settings: {exc}")

    def apply_system_output(self):
        """Reopen PortAudio on the current macOS default output after routing changes."""
        try:
            old_stream = self.stream
            old_stream.stop()
            old_stream.close()
            self.stream = self._new_output_stream()
            self.stream.start()
            import sounddevice as sd
            device = sd.query_devices(kind="output")
            self.local_output_muted = self.active_cast is not None
            name = device.get("name", "selected system output")
            self.speaker_status.set(f"VYNL output: {name}")
        except Exception as exc:
            self.speaker_status.set(f"Could not switch output: {exc}")

    def discover_google_speakers(self):
        if self.speaker_window is None or not self.speaker_window.winfo_exists():
            return
        self.speaker_status.set("Looking for Google speakers…")

        def discover():
            try:
                import pychromecast
                devices, browser = pychromecast.get_chromecasts(timeout=5)
                devices.sort(key=lambda cast: cast.cast_info.friendly_name.casefold())
                self.messages.put(("cast-devices", (devices, browser)))
            except Exception as exc:
                self.messages.put(("cast-error", str(exc)))
        threading.Thread(target=discover, name="vynl-cast-discovery", daemon=True).start()

    @staticmethod
    def _local_ip_for(host):
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            probe.connect((host, 8009))
            return probe.getsockname()[0]

    def connect_google_speaker(self):
        if not self.cast_devices:
            self.speaker_status.set("No Google speaker selected.")
            return
        selection = self.cast_list.curselection()
        index = selection[0] if selection else 0
        cast = self.cast_devices[index]
        self.speaker_status.set(f"Connecting to {cast.cast_info.friendly_name}…")

        def connect():
            try:
                self.pcm_stream.start()
                cast.wait(timeout=10)
                # A Nest speaker may still advertise a Bluetooth session. End
                # that receiver before loading VYNL's default Cast media app.
                cast.quit_app()
                time.sleep(.75)
                local_ip = self._local_ip_for(cast.cast_info.host)
                url = f"http://{local_ip}:{self.pcm_stream.port}/vynl.mp3"
                cast.media_controller.play_media(url, "audio/mpeg", title="VYNL Live",
                                                 stream_type="LIVE")
                self.active_cast = cast
                self.local_output_muted = True
                self.messages.put(("cast-status",
                                   f"Streaming to {cast.cast_info.friendly_name} • Mac muted"))
            except Exception as exc:
                self.local_output_muted = False
                self.messages.put(("cast-error", str(exc)))
        threading.Thread(target=connect, name="vynl-cast-connect", daemon=True).start()

    def stop_google_speaker(self):
        cast = self.active_cast
        if cast is None:
            if self.speaker_window and self.speaker_window.winfo_exists():
                self.speaker_status.set("Google Cast is not active.")
            return

        def stop_cast():
            try:
                cast.media_controller.stop()
                cast.disconnect(timeout=5)
            except Exception:
                pass
            self.active_cast = None
            self.local_output_muted = False
            self.messages.put(("cast-status", "Google Cast stopped • Mac output restored"))
        threading.Thread(target=stop_cast, name="vynl-cast-stop", daemon=True).start()

    def spotify_play_match(self, title, artist):
        identity = track_identity(title, artist)
        if not self.spotify_sync or identity == self.spotify_last_track:
            return
        self.spotify_last_track = identity
        position = self.current_track_position()

        def play():
            try:
                device, duration_ms = self.spotify.pulse_match(title, artist, position)
                self.messages.put(("spotify-play", (device, duration_ms)))
            except Exception as exc:
                self.spotify_last_track = None
                self.messages.put(("spotify-error", str(exc)))
        threading.Thread(target=play, name="vynl-spotify-play", daemon=True).start()

    def recognition_loop(self):
        next_attempt = time.monotonic() + RECOGNITION_SECONDS
        while not self.stop.wait(0.25):
            if not self.capture_has_audio:
                self.identify.clear()
                next_attempt = time.monotonic() + 2
                continue
            force = self.identify.is_set()
            if not force and (not self.auto_identify or time.monotonic() < next_attempt):
                continue
            with self.samples_lock:
                ready = len(self.samples) >= RECOGNITION_BLOCKS
                sample_blocks = self.sample_blocks
            if not ready:
                next_attempt = time.monotonic() + 3
                self.identify.clear()
                continue
            if (not force and
                    sample_blocks - self.last_recognition_block < MIN_NEW_RECOGNITION_BLOCKS):
                next_attempt = time.monotonic() + 2
                continue
            with self.samples_lock:
                pcm = b"".join(self.samples)
                sample_blocks = self.sample_blocks
            captured_at = time.monotonic()
            self.identify.clear()
            self.last_recognition_block = sample_blocks
            next_attempt = time.monotonic() + AUTO_RECOGNITION_INTERVAL
            try:
                with tempfile.NamedTemporaryFile(suffix=".wav") as handle:
                    with wave.open(handle.name, "wb") as wav:
                        wav.setparams((CHANNELS, 2, RATE, 0, "NONE", "not compressed"))
                        wav.writeframes(pcm)
                    match = asyncio.run(recognize_file(handle.name))
                if match and match.get("match_offset") is not None:
                    # The matched offset points at the beginning of the query.
                    # Advance through the 10-second window and request latency.
                    match["position"] = max(
                        0.0, match["match_offset"] + RECOGNITION_SECONDS
                        + (time.monotonic() - captured_at))
                if match and not match.get("duration"):
                    try:
                        match["duration"] = lookup_track_duration(match["title"], match["artist"])
                    except Exception:
                        # Catalogue enrichment is cosmetic. Recognition/playback
                        # continues if it is unavailable or has no matching release.
                        pass
                if match:
                    try:
                        match["lyrics_data"] = lookup_lyrics(
                            match["title"], match["artist"], match.get("duration"))
                        if not match.get("duration") and match["lyrics_data"]:
                            match["duration"] = match["lyrics_data"].get("duration")
                    except Exception:
                        match["lyrics_data"] = None
                self.messages.put(("match", match))
            except Exception as exc:
                self.messages.put(("status", f"Recognition unavailable: {exc}"))

    def show_match(self, match):
        if not match:
            self.hero.itemconfigure(self.status, text="No confident match yet • listening again")
            return
        identity = (match["title"], match["artist"])
        identity_key = track_identity(*identity)
        self.hero.itemconfigure(self.title, text=match["title"])
        self.hero.itemconfigure(self.artist, text=match["artist"])
        self.hero.itemconfigure(self.status, text="Recognized from your record")
        new_track = identity_key != self.last_match_key
        measured_position = match.get("position")
        if new_track:
            initial_position = (measured_position if isinstance(measured_position, (int, float))
                                else RECOGNITION_SECONDS)
            self.match_started_at = time.monotonic() - initial_position
            self.last_displayed_elapsed = max(0.0, float(initial_position))
            self.track_duration = match.get("duration")
            self.lyrics_data = match.get("lyrics_data")
            self.last_match = identity
            self.last_match_key = identity_key
            self.spotify_play_match(*identity)
        else:
            if isinstance(measured_position, (int, float)) and self.match_started_at is not None:
                predicted = time.monotonic() - self.match_started_at
                error = measured_position - predicted
                # Reject edition mismatches, then gently correct normal recognition
                # error so the visible clock never jumps several seconds backward.
                if abs(error) <= 20:
                    correction = max(-1.5, min(1.5, error * .35))
                    self.match_started_at -= correction
            if match.get("lyrics_data") and not self.lyrics_data:
                self.lyrics_data = match["lyrics_data"]
        if match.get("duration") and not self.track_duration:
            # Lock duration after the first valid lookup so different catalog
            # editions cannot make the progress bar jump on later matches.
            self.track_duration = match["duration"]
        lyric_lines = match.get("lyrics") or []
        self.hero.itemconfigure(self.lyrics, text="\n".join(lyric_lines[:3]),
                                state="normal" if lyric_lines else "hidden")
        if not new_track or not match["artwork"]:
            self.publish_now_playing()
            return
        try:
            from PIL import Image
            data = urllib.request.urlopen(match["artwork"], timeout=5).read()
            image = Image.open(io.BytesIO(data)).convert("RGB")
            self.artwork_source = image
            self._layout_hero()
            self.publish_now_playing()
        except Exception as exc:
            self.hero.itemconfigure(self.status, text=f"Matched; artwork unavailable: {exc}")

    def poll(self):
        try:
            for _ in range(20):
                kind, value = self.messages.get_nowait()
                if kind == "match":
                    self.show_match(value)
                elif kind == "status":
                    self.hero.itemconfigure(self.status, text=value)
                elif kind == "control":
                    action, error = value
                    if error:
                        self.hero.itemconfigure(self.status, text=f"Control request failed: {error}")
                    else:
                        self.ui_streaming = action == "start"
                        self.hero.itemconfigure(
                            self.status,
                            text="Streaming from VYNL" if self.ui_streaming else "Stream stopped")
                        self._update_control_state()
                elif kind == "spotify-ready":
                    self.spotify_syncing = False
                    self.spotify_sync = True
                    self.hero.itemconfigure(self.spotify_button, text="SPOTIFY SYNC  •  ON",
                                            fill="#b9f5c7")
                    self.hero.itemconfigure(
                        self.status, text="Spotify Sync ready • matches use a brief silent pulse")
                    if self.last_match:
                        self.spotify_play_match(*self.last_match)
                elif kind == "spotify-play":
                    device, duration_ms = value
                    if duration_ms and not self.track_duration:
                        self.track_duration = duration_ms / 1000
                    self.hero.itemconfigure(
                        self.status, text=f"Spotify activity synced silently on {device}")
                elif kind == "spotify-error":
                    self.spotify_syncing = False
                    self.hero.itemconfigure(self.spotify_button,
                                            text="SPOTIFY SYNC  •  RETRY", fill="#f0bac0")
                    self.hero.itemconfigure(self.status, text=f"Spotify: {value}")
                elif kind == "audio-silence":
                    if self.audio_paused_at is None:
                        self.last_displayed_elapsed = self.current_track_position()
                        self.audio_paused_at = value
                    self.hero.itemconfigure(self.status,
                                            text="No audio signal • playback position paused")
                elif kind == "audio-active":
                    if self.audio_paused_at is not None and self.match_started_at is not None:
                        self.match_started_at += max(0.0, value - self.audio_paused_at)
                    self.audio_paused_at = None
                    self.hero.itemconfigure(self.status, text="Audio signal detected • identifying")
                    self.identify.set()
                elif kind == "cast-devices":
                    devices, browser = value
                    if self.cast_browser is not None:
                        try:
                            self.cast_browser.stop_discovery()
                        except Exception:
                            pass
                    self.cast_browser = browser
                    self.cast_devices = devices
                    if self.speaker_window and self.speaker_window.winfo_exists():
                        self.cast_list.delete(0, self.tk.END)
                        for cast in devices:
                            self.cast_list.insert(self.tk.END, cast.cast_info.friendly_name)
                        if devices:
                            self.cast_list.selection_set(0)
                        self.speaker_status.set(
                            f"Found {len(devices)} Google speaker{'s' if len(devices) != 1 else ''}.")
                elif kind == "cast-status":
                    if self.speaker_window and self.speaker_window.winfo_exists():
                        self.speaker_status.set(value)
                elif kind == "cast-error":
                    self.local_output_muted = False
                    if self.speaker_window and self.speaker_window.winfo_exists():
                        self.speaker_status.set(f"Google Cast: {value}")
        except queue.Empty:
            pass
        if not self.stop.is_set():
            stats = self.jitter.snapshot()
            if self.peer_ip and stats["packets"]:
                self.hero.itemconfigure(self.connection, text="● VYNL CONNECTED", fill="#a9f4ba")
                self.hero.itemconfigure(self.connection_badge, fill="#21352a", outline="#63866d")
                self.hero.itemconfigure(
                    self.metrics,
                    text=f"{self.peer_ip}   •   {stats['buffer_ms']} ms buffered   •   "
                         f"{stats['underflows']} underruns")
            elif self.peer_ip:
                self.hero.itemconfigure(self.connection, text="● VYNL READY", fill="#a9f4ba")
                self.hero.itemconfigure(self.connection_badge, fill="#21352a", outline="#63866d")
            else:
                self.hero.itemconfigure(self.connection, text="● SEARCHING", fill="#d4ced9")
                self.hero.itemconfigure(self.connection_badge, fill="#302d34", outline="#625e68")
            self.update_progress()
            self.update_lyrics_page()
            if self.match_started_at and time.monotonic() - self.last_board_publish >= 2:
                self.publish_now_playing()
            self.root.after(250, self.poll)

    def _update_control_state(self):
        play, _, _ = self.control_items["start"]
        stop, _, _ = self.control_items["stop"]
        self.hero.itemconfigure(play, fill="#1ed760" if self.ui_streaming else "#dedbe2")
        self.hero.itemconfigure(stop, fill="#dedbe2")

    def publish_now_playing(self):
        """Share compact metadata with the OLED; never touches the audio socket."""
        if not self.peer_ip or self.last_match is None or self.match_started_at is None:
            return
        title, artist = self.last_match
        elapsed = int(self.current_track_position())
        duration = int(self.track_duration or 0)
        self.last_board_publish = time.monotonic()

        def send():
            payload = urllib.parse.urlencode({"title": title, "artist": artist,
                                               "elapsed": elapsed, "duration": duration}).encode()
            request = urllib.request.Request(f"http://{self.peer_ip}/api/now-playing",
                                             data=payload, method="POST")
            try:
                urllib.request.urlopen(request, timeout=1).read()
            except Exception:
                pass
        threading.Thread(target=send, name="vynl-oled-update", daemon=True).start()

    def current_track_position(self):
        """Return a bounded, monotonic position shared by UI, lyrics, and OLED."""
        if self.match_started_at is None:
            return 0.0
        clock = self.audio_paused_at if self.audio_paused_at is not None else time.monotonic()
        measured = max(0.0, clock - self.match_started_at)
        self.last_displayed_elapsed = max(self.last_displayed_elapsed, measured)
        if self.track_duration:
            self.last_displayed_elapsed = min(self.last_displayed_elapsed,
                                              float(self.track_duration))
        return self.last_displayed_elapsed

    def update_progress(self):
        if self.match_started_at is None:
            return
        elapsed = int(self.current_track_position())
        if self.track_duration:
            total = int(self.track_duration)
            elapsed = min(elapsed, total)
            fraction = elapsed / total
            elapsed_label = f"{elapsed // 60}:{elapsed % 60:02d}"
            total_label = f"{total // 60}:{total % 60:02d}"
        else:
            fraction = 0.0
            elapsed_label = f"{elapsed // 60}:{elapsed % 60:02d}"
            total_label = "--:--"
        width = self.progress_right - self.progress_left
        self.hero.coords(self.progress_fill, self.progress_left, self.progress_top,
                         self.progress_left + max(2, int(width * fraction)), self.progress_bottom)
        self.hero.itemconfigure(self.elapsed_text, text=elapsed_label)
        self.hero.itemconfigure(self.progress_text, text=total_label)

    def close(self):
        self.stop.set()
        if self.active_cast is not None:
            try:
                self.active_cast.media_controller.stop()
                self.active_cast.disconnect(timeout=2)
            except Exception:
                pass
        if self.cast_browser is not None:
            try:
                self.cast_browser.stop_discovery()
            except Exception:
                pass
        self.pcm_stream.close()
        self.stream.stop()
        self.stream.close()
        self.root.destroy()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--device", help="VYNL IPv4 address; default uses broadcast discovery")
    parser.add_argument("--broadcast", default="255.255.255.255")
    parser.add_argument("--port", type=int, default=5004)
    args = parser.parse_args()
    import tkinter as tk
    root = tk.Tk()
    VynlGui(root, args.device, args.broadcast, args.port)
    root.mainloop()


if __name__ == "__main__":
    main()
