"""Optional Spotify Connect activity sync (off by default).

VYNL never streams vinyl audio to Spotify. When Spotify Sync is enabled, a
confident record match is looked up in the Spotify catalog and briefly played,
muted, on this Mac's Spotify client so Spotify's own activity reflects the
record; playback is then paused and the previous volume restored.

Threading/error contract: every public method is safe to call from a worker
thread and never raises. Methods that perform an action return a
``SpotifyResult`` (truthy on success, ``.reason`` explains failures/skips).
For compatibility with callers that unpack ``device, duration_ms = ...``,
iterating a failed result raises ``SpotifyError`` carrying the reason, so the
legacy ``try: device, duration = pulse_match(...)`` pattern keeps working.
"""
import base64
import errno
import hashlib
import http.server
import json
import math
import os
import platform
import re
import secrets
import ssl
import stat
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
import difflib

from ..recognition.metadata import normalize_track_text
from ..settings import SPOTIFY_CONFIG

SPOTIFY_REDIRECT_URI = "http://127.0.0.1:8765/callback"
SPOTIFY_CALLBACK_ADDRESS = ("127.0.0.1", 8765)
SPOTIFY_SCOPES = "user-read-playback-state user-modify-playback-state"
SPOTIFY_AUTHORIZE_URL = "https://accounts.spotify.com/authorize"
SPOTIFY_TOKEN_URL = "https://accounts.spotify.com/api/token"
SPOTIFY_API_BASE = "https://api.spotify.com/v1"

AUTH_TIMEOUT_SECONDS = 180
TOKEN_EXPIRY_SKEW_SECONDS = 60
HTTP_TIMEOUT_SECONDS = 10
MAX_RETRY_AFTER_SECONDS = 5.0      # longer Retry-After values fail fast
MAX_RATE_LIMIT_RETRIES = 2
MATCH_THRESHOLD = .72
MIN_TITLE_SCORE = .70
MIN_ARTIST_SCORE = .50

_TOKEN_KEYS = ("access_token", "refresh_token", "expires_at", "scope", "token_type")


class SpotifyError(RuntimeError):
    """Raised only by private helpers and by unpacking a failed SpotifyResult."""


class SpotifyAuthRequired(SpotifyError):
    """The stored grant is missing or revoked; the user must sign in again."""


class SpotifyResult:
    """Outcome of a Spotify action. Truthy only when the action succeeded."""

    __slots__ = ("ok", "reason", "device", "duration_ms", "skipped", "track_uri")

    def __init__(self, ok, reason="", device=None, duration_ms=None, skipped=False,
                 track_uri=None):
        self.ok = bool(ok)
        self.reason = reason or ""
        self.device = device
        self.duration_ms = duration_ms
        self.skipped = bool(skipped)
        self.track_uri = track_uri

    @classmethod
    def failure(cls, reason, skipped=False):
        return cls(False, reason, skipped=skipped)

    def __bool__(self):
        return self.ok

    def __iter__(self):
        # Legacy tuple API: ``device, duration_ms = result``.
        if not self.ok:
            raise SpotifyError(self.reason or "Spotify action failed")
        return iter((self.device, self.duration_ms))

    def __repr__(self):
        state = "ok" if self.ok else ("skipped" if self.skipped else "failed")
        return f"SpotifyResult({state}, {self.reason!r}, device={self.device!r})"


# --- transport seams (patched in tests; never call Spotify from tests) -------

def _http_request(method, url, headers=None, body=None, timeout=HTTP_TIMEOUT_SECONDS):
    """Perform one HTTPS request. Returns ``(status, headers, body_bytes)``.

    HTTP error statuses are returned, not raised; transport failures raise
    ``OSError`` (``urllib.error.URLError`` is a subclass).
    """
    import certifi
    request = urllib.request.Request(url, data=body, method=method, headers=headers or {})
    context = ssl.create_default_context(cafile=certifi.where())
    try:
        with urllib.request.urlopen(request, timeout=timeout, context=context) as response:
            return response.status, dict(response.headers.items()), response.read()
    except urllib.error.HTTPError as exc:
        try:
            payload = exc.read()
        except Exception:
            payload = b""
        return exc.code, dict((exc.headers or {}).items()), payload


def _open_browser(url):
    return webbrowser.open(url)


def _bind_callback_server(handler):
    return http.server.HTTPServer(SPOTIFY_CALLBACK_ADDRESS, handler)


# --- pure helpers -------------------------------------------------------------

def _parse_callback(path, expected_state):
    """Validate an OAuth redirect. Returns ``{"code": ...}`` or ``{"error": ...}``,
    or ``None`` when the request is not the callback (e.g. /favicon.ico)."""
    parsed = urllib.parse.urlparse(path or "")
    if parsed.path != "/callback":
        return None
    query = urllib.parse.parse_qs(parsed.query)
    state = (query.get("state") or [""])[0]
    if not expected_state or not secrets.compare_digest(
            state.encode("utf-8", "replace"), expected_state.encode("utf-8")):
        return {"error": "Spotify authorization failed a security check (state mismatch)"}
    error = (query.get("error") or [""])[0]
    if error:
        if error == "access_denied":
            return {"error": "Spotify authorization was cancelled"}
        return {"error": f"Spotify authorization failed ({error[:60]})"}
    code = (query.get("code") or [""])[0]
    if not code:
        return {"error": "Spotify authorization returned no code"}
    return {"code": code}


_VERSION_WORDS = (r"remaster(?:ed)?|live|feat\.?|ft\.?|featuring|with|mono|stereo|version|"
                  r"edit|mix|deluxe|bonus|demo|anniversary|edition|single|acoustic|explicit|"
                  r"clean|bonus track|from")
_BRACKETED = re.compile(r"\s*[\(\[][^\)\]]*[\)\]]")
_DASH_SUFFIX = re.compile(r"\s+[-–—]\s+.*\b(?:" + _VERSION_WORDS + r"|\d{4})\b.*$",
                          re.IGNORECASE)
_FEAT_TAIL = re.compile(r"\s+(?:feat\.?|ft\.?|featuring)\s+.*$", re.IGNORECASE)
_LIVE = re.compile(r"\blive\b", re.IGNORECASE)


def clean_title(title):
    """Strip version decoration: remaster/live/feat. tags and parenthetical suffixes."""
    value = str(title or "")
    value = _BRACKETED.sub("", value)
    value = _DASH_SUFFIX.sub("", value)
    value = _FEAT_TAIL.sub("", value)
    cleaned = normalize_track_text(value)
    return cleaned or normalize_track_text(title)


def _ratio(left, right):
    if not left or not right:
        return 0.0
    return difflib.SequenceMatcher(None, left, right).ratio()


def match_score(title, artist, candidate_title, candidate_artists):
    """Score a catalog candidate in [0, 1]; returns (score, title_score, artist_score)."""
    wanted_title = clean_title(title)
    found_title = clean_title(candidate_title)
    title_score = max(_ratio(wanted_title, found_title),
                      _ratio(normalize_track_text(title), normalize_track_text(candidate_title)))
    wanted_artist = normalize_track_text(artist)
    names = [normalize_track_text(name) for name in candidate_artists if name]
    joined = " ".join(names)
    artist_score = max([_ratio(wanted_artist, name) for name in names + [joined]] or [0.0])
    # Recognizers often report "A & B" while Spotify lists A and B separately.
    if names and wanted_artist and any(name and name in wanted_artist for name in names):
        artist_score = max(artist_score, .9)
    score = title_score * .7 + artist_score * .3
    # Prefer studio versions unless the record itself is a live recording.
    if _LIVE.search(str(candidate_title or "")) and not _LIVE.search(str(title or "")):
        score -= .05
    return score, title_score, artist_score


def clamp_position_ms(position_seconds, duration_ms):
    try:
        seconds = float(position_seconds or 0)
    except (TypeError, ValueError):
        seconds = 0.0
    if not math.isfinite(seconds) or seconds < 0:
        seconds = 0.0
    position_ms = int(seconds * 1000)
    if isinstance(duration_ms, (int, float)) and not isinstance(duration_ms, bool) \
            and duration_ms > 0:
        position_ms = min(position_ms, max(0, int(duration_ms) - 1000))
    return position_ms


def _machine_name_key():
    try:
        name = platform.node() or ""
    except Exception:
        name = ""
    name = re.sub(r"\.local$", "", name, flags=re.IGNORECASE)
    return re.sub(r"[^a-z0-9]", "", name.casefold())


def _device_name_key(name):
    return re.sub(r"[^a-z0-9]", "", str(name or "").casefold())


def _retry_after_seconds(headers):
    for key, value in (headers or {}).items():
        if str(key).lower() == "retry-after":
            try:
                return max(0.0, float(value))
            except (TypeError, ValueError):
                return 1.0
    return 1.0


class SpotifyConnect:
    """Small Spotify PKCE client; tokens stay in the user's Application Support."""

    def __init__(self, config_path=SPOTIFY_CONFIG):
        self.config_path = config_path
        self.data = self._load()

    # --- state helpers (tolerate instances built with __new__) --------------

    def _lock(self):
        return self.__dict__.setdefault("_state_lock", threading.RLock())

    def _auth_lock(self):
        return self.__dict__.setdefault("_authorize_lock", threading.Lock())

    def _pulse_lock(self):
        return self.__dict__.setdefault("_sync_lock", threading.Lock())

    def _data(self):
        return self.__dict__.setdefault("data", {})

    def _path(self):
        return self.__dict__.get("config_path") or SPOTIFY_CONFIG

    # --- token file -----------------------------------------------------------

    def _load(self):
        path = self._path()
        try:
            mode = os.stat(path).st_mode
            if mode & 0o077:
                os.chmod(path, stat.S_IRUSR | stat.S_IWUSR)
        except OSError:
            pass
        try:
            with open(path, encoding="utf-8") as handle:
                data = json.load(handle)
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def _save(self):
        """Atomically write the token file with owner-only permissions."""
        path = self._path()
        folder = os.path.dirname(path) or "."
        with self._lock():
            snapshot = dict(self._data())
            os.makedirs(folder, mode=0o700, exist_ok=True)
            handle, temporary = tempfile.mkstemp(prefix=".spotify-", suffix=".tmp", dir=folder)
            try:
                if hasattr(os, "fchmod"):
                    os.fchmod(handle, 0o600)
                with os.fdopen(handle, "w", encoding="utf-8") as stream:
                    json.dump(snapshot, stream, indent=2)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(temporary, path)
                os.chmod(path, 0o600)
            except BaseException:
                try:
                    os.unlink(temporary)
                except OSError:
                    pass
                raise

    def _reload(self):
        # Authorization may finish in a helper process while the packaged app
        # is already open, so the file on disk is authoritative when readable.
        saved = self._load()
        if saved:
            with self._lock():
                self.data = saved

    def _clear_tokens(self):
        with self._lock():
            data = self._data()
            for key in _TOKEN_KEYS:
                data.pop(key, None)
            try:
                self._save()
            except OSError:
                pass

    @property
    def configured(self):
        try:
            return bool(self._data().get("client_id"))
        except Exception:
            return False

    @property
    def authorized(self):
        try:
            return bool(self._data().get("refresh_token") or self._data().get("access_token"))
        except Exception:
            return False

    # --- authorization ----------------------------------------------------------

    @staticmethod
    def _pkce_challenge(verifier):
        digest = hashlib.sha256(verifier.encode("ascii")).digest()
        return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")

    def authorize(self, timeout=AUTH_TIMEOUT_SECONDS):
        """Run the browser PKCE flow. Returns a SpotifyResult; never raises."""
        lock = self._auth_lock()
        if not lock.acquire(blocking=False):
            return SpotifyResult.failure("Spotify authorization is already in progress")
        try:
            return self._authorize(timeout)
        except Exception as exc:  # last-resort guard: never raise into the caller
            return SpotifyResult.failure(_reason(exc, "Spotify authorization failed"))
        finally:
            lock.release()

    def _authorize(self, timeout):
        client_id = self._data().get("client_id")
        if not client_id:
            return SpotifyResult.failure("Spotify client ID is not configured")
        verifier = secrets.token_urlsafe(64)
        state = secrets.token_urlsafe(24)
        outcome = {}

        class Callback(http.server.BaseHTTPRequestHandler):
            def do_GET(inner):
                parsed = _parse_callback(inner.path, state)
                if parsed is None:
                    inner.send_response(404)
                    inner.send_header("Content-Length", "0")
                    inner.end_headers()
                    return
                if not outcome:
                    outcome.update(parsed)
                ok = "code" in parsed
                body = ("VYNL is connected to Spotify. You can close this window."
                        if ok else "Spotify connection was not completed. "
                                   "Return to VYNL to try again.").encode()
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
        try:
            server = _bind_callback_server(Callback)
        except OSError as exc:
            if exc.errno in (errno.EADDRINUSE, getattr(errno, "WSAEADDRINUSE", -1)):
                return SpotifyResult.failure(
                    "Port 8765 is in use; close the other app using it and try again")
            return SpotifyResult.failure("Could not start the local Spotify sign-in listener")
        try:
            try:
                opened = _open_browser(f"{SPOTIFY_AUTHORIZE_URL}?{params}")
            except Exception:
                opened = False
            if not opened:
                return SpotifyResult.failure("Could not open a web browser for Spotify sign-in")
            deadline = time.monotonic() + max(1.0, float(timeout))
            while not outcome:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return SpotifyResult.failure("Spotify authorization timed out")
                server.timeout = min(1.0, remaining)
                server.handle_request()
        finally:
            server.server_close()
        if "code" not in outcome:
            return SpotifyResult.failure(outcome.get("error") or "Spotify authorization failed")
        try:
            self._exchange_token({
                "client_id": client_id,
                "grant_type": "authorization_code",
                "code": outcome["code"],
                "redirect_uri": SPOTIFY_REDIRECT_URI,
                "code_verifier": verifier,
            })
        except SpotifyError as exc:
            return SpotifyResult.failure(str(exc))
        return SpotifyResult(True, "Spotify connected")

    def _exchange_token(self, fields):
        """POST to the token endpoint and persist the result. Raises SpotifyError."""
        try:
            status, _headers, payload = _http_request(
                "POST", SPOTIFY_TOKEN_URL,
                headers={"Content-Type": "application/x-www-form-urlencoded"},
                body=urllib.parse.urlencode(fields).encode())
        except OSError as exc:
            raise SpotifyError("Spotify is unreachable; check the network") from exc
        try:
            token = json.loads(payload or b"{}")
        except (TypeError, ValueError):
            token = {}
        if not isinstance(token, dict):
            token = {}
        if status in (400, 401):
            # invalid_grant / revoked refresh token: a fresh sign-in is required.
            raise SpotifyAuthRequired(
                "Spotify sign-in expired; turn Spotify Sync on again to reconnect")
        if status != 200 or not token.get("access_token"):
            raise SpotifyError(f"Spotify sign-in failed (HTTP {status})")
        try:
            expires_in = int(token.get("expires_in", 3600))
        except (TypeError, ValueError):
            expires_in = 3600
        with self._lock():
            data = self._data()
            data["access_token"] = token["access_token"]
            # Spotify may rotate refresh tokens; keep the old one when it doesn't.
            if token.get("refresh_token"):
                data["refresh_token"] = token["refresh_token"]
            for key in ("scope", "token_type"):
                if token.get(key):
                    data[key] = token[key]
            data["expires_at"] = time.time() + max(0, expires_in)
            try:
                self._save()
            except OSError as exc:
                raise SpotifyError("Could not save Spotify sign-in") from exc

    def _refresh(self, expected_access=None):
        """Refresh the access token once; concurrent callers share the result."""
        with self._lock():
            data = self._data()
            if expected_access is not None and data.get("access_token") != expected_access \
                    and data.get("access_token"):
                return data["access_token"]  # another thread already refreshed
            refresh = data.get("refresh_token")
            if not refresh:
                raise SpotifyAuthRequired("Spotify sign-in required; turn Spotify Sync on")
            try:
                self._exchange_token({
                    "client_id": data.get("client_id"),
                    "grant_type": "refresh_token",
                    "refresh_token": refresh,
                })
            except SpotifyAuthRequired:
                self._clear_tokens()
                raise
            return self._data()["access_token"]

    def _access_token(self, interactive=True):
        """Return a valid access token. Private; raises SpotifyError on failure.

        ``interactive`` allows opening the browser when no grant exists; the
        playback worker passes False so a sync never pops up a sign-in page.
        """
        self._reload()
        with self._lock():
            data = self._data()
            if not data.get("client_id"):
                raise SpotifyError("Spotify setup is incomplete")
            token = data.get("access_token")
            try:
                expires_at = float(data.get("expires_at", 0))
            except (TypeError, ValueError):
                expires_at = 0.0
            if token and time.time() < expires_at - TOKEN_EXPIRY_SKEW_SECONDS:
                return token
            if data.get("refresh_token"):
                try:
                    return self._refresh()
                except SpotifyAuthRequired:
                    if not interactive:
                        raise
        if not interactive:
            raise SpotifyAuthRequired("Spotify sign-in required; turn Spotify Sync on")
        result = self.authorize()
        if not result:
            raise SpotifyAuthRequired(result.reason)
        token = self._data().get("access_token")
        if not token:
            raise SpotifyAuthRequired("Spotify sign-in did not complete")
        return token

    def connect(self):
        """Ensure a usable sign-in (may open the browser). Returns SpotifyResult."""
        try:
            self._access_token(interactive=True)
            return SpotifyResult(True, "Spotify connected")
        except SpotifyError as exc:
            return SpotifyResult.failure(str(exc))
        except Exception as exc:
            return SpotifyResult.failure(_reason(exc, "Spotify connection failed"))

    # --- Web API ----------------------------------------------------------------

    def _api(self, method, path, body=None):
        """Call the Web API. Returns parsed JSON or None (204/empty). Raises SpotifyError."""
        blocked_until = self.__dict__.get("_rate_limited_until", 0)
        if time.monotonic() < blocked_until:
            raise SpotifyError("Spotify rate limit active; will retry later")
        data = json.dumps(body).encode() if body is not None else None
        token = self._access_token(interactive=False)
        refreshed = False
        rate_retries = 0
        while True:
            headers = {"Authorization": f"Bearer {token}"}
            if data is not None:
                headers["Content-Type"] = "application/json"
            try:
                status, response_headers, payload = _http_request(
                    method, f"{SPOTIFY_API_BASE}{path}", headers=headers, body=data)
            except OSError as exc:
                raise SpotifyError("Spotify is unreachable; check the network") from exc
            if status == 401 and not refreshed:
                refreshed = True
                token = self._refresh(expected_access=token)
                continue
            if status == 429:
                wait = _retry_after_seconds(response_headers)
                if wait > MAX_RETRY_AFTER_SECONDS or rate_retries >= MAX_RATE_LIMIT_RETRIES:
                    self.__dict__["_rate_limited_until"] = time.monotonic() + min(wait, 600)
                    raise SpotifyError(f"Spotify rate limit; retry in {int(math.ceil(wait))} s")
                rate_retries += 1
                time.sleep(wait)
                continue
            if status == 401:
                raise SpotifyAuthRequired("Spotify sign-in expired; turn Spotify Sync on again")
            if 200 <= status < 300:
                payload = (payload or b"").strip()
                if status == 204 or not payload:
                    return None
                try:
                    return json.loads(payload)
                except (TypeError, ValueError):
                    # Playback endpoints may return a short non-JSON success body.
                    return None
            try:
                detail = json.loads(payload or b"{}").get("error", {}).get("message")
            except Exception:
                detail = None
            if status == 403 and not detail:
                detail = "Spotify refused playback control (Premium is required)"
            if status == 404 and not detail:
                detail = "No active Spotify device"
            raise SpotifyError(str(detail or f"Spotify returned HTTP {status}")[:160])

    # --- catalog --------------------------------------------------------------

    def find_track(self, title, artist):
        """Best confident catalog match or None (also None on any error)."""
        try:
            return self._find_track(title, artist)
        except Exception:
            return None

    def _find_track(self, title, artist):
        title = str(title or "").strip()
        artist = str(artist or "").strip()
        if not title:
            return None
        search_title = clean_title(title) or title
        queries = [f'track:"{search_title.replace(chr(34), "")}" '
                   f'artist:"{artist.replace(chr(34), "")}"',
                   f"{search_title} {artist}".strip()]
        best, best_score = None, 0.0
        seen = set()
        for text in queries:
            query = urllib.parse.urlencode({"q": text, "type": "track", "limit": 10})
            result = self._api("GET", f"/search?{query}") or {}
            items = ((result.get("tracks") or {}).get("items") or []) \
                if isinstance(result, dict) else []
            for item in items:
                if not isinstance(item, dict) or not item.get("uri"):
                    continue
                if item.get("uri") in seen or item.get("is_playable") is False:
                    continue
                seen.add(item.get("uri"))
                names = [a.get("name", "") for a in item.get("artists") or []
                         if isinstance(a, dict)]
                score, title_score, artist_score = match_score(
                    title, artist, item.get("name", ""), names)
                if title_score < MIN_TITLE_SCORE or (artist and artist_score < MIN_ARTIST_SCORE):
                    continue
                if score > best_score:
                    best, best_score = item, score
            if best_score >= .95:
                break
        return best if best_score >= MATCH_THRESHOLD else None

    def find_track_uri(self, title, artist):
        track = self.find_track(title, artist)
        return track.get("uri") if track else None

    # --- devices --------------------------------------------------------------

    def preferred_device(self, computer_only=False, devices_out=None):
        """Pick a device (this Mac first when ``computer_only``); None if unavailable."""
        try:
            result = self._api("GET", "/me/player/devices") or {}
            devices = result.get("devices") or [] if isinstance(result, dict) else []
            devices = [device for device in devices if isinstance(device, dict)]
            if devices_out is not None:
                devices_out.extend(devices)
            usable = [device for device in devices
                      if not device.get("is_restricted") and device.get("id")]
            if computer_only:
                usable = [device for device in usable
                          if str(device.get("type", "")).casefold() == "computer"
                          and device.get("supports_volume")]
                machine = _machine_name_key()
                if machine:
                    mine = [device for device in usable
                            if _device_name_key(device.get("name")) == machine]
                    if mine:
                        usable = mine
            return next((device for device in usable if device.get("is_active")),
                        usable[0] if usable else None)
        except Exception:
            return None

    # --- playback -------------------------------------------------------------

    def play_match(self, title, artist, position_seconds=0.0):
        """Audibly play the match on the preferred device. Returns SpotifyResult."""
        try:
            track = self.find_track(title, artist)
            if not track or not track.get("uri"):
                return SpotifyResult.failure("Spotify could not find a confident track match",
                                             skipped=True)
            device = self.preferred_device()
            if not device:
                return SpotifyResult.failure("Open Spotify on a speaker or device first",
                                             skipped=True)
            device_query = urllib.parse.urlencode({"device_id": device["id"]})
            duration_ms = track.get("duration_ms")
            self._api("PUT", f"/me/player/play?{device_query}",
                      {"uris": [track["uri"]],
                       "position_ms": clamp_position_ms(position_seconds, duration_ms)})
            return SpotifyResult(True, "Playing on Spotify",
                                 device=device.get("name") or "Spotify device",
                                 duration_ms=duration_ms, track_uri=track["uri"])
        except Exception as exc:
            return SpotifyResult.failure(_reason(exc, "Spotify playback failed"))

    def _user_playback_conflict(self, device, devices, track_uri):
        """Return a skip reason if the user is actively listening to something else."""
        known = devices or [device]
        if not any(d.get("is_active") for d in known):
            return None  # nothing can be playing without an active device
        state = self._api("GET", "/me/player")
        if not isinstance(state, dict) or not state.get("is_playing"):
            return None
        item = state.get("item") or {}
        if isinstance(item, dict) and item.get("uri") == track_uri:
            return "Spotify is already playing this track"
        where = (state.get("device") or {}).get("name") or "another device"
        return f"Skipped: Spotify is playing something else on {where}"

    def sync_match(self, title, artist, position_seconds=0.0, pulse_seconds=0.35):
        """Silently expose the match to Spotify activity, then pause and restore volume.

        Never raises. Skips (with a reason) when there's no confident match,
        no Spotify on this Mac, or the user is already listening to something
        else. Volume is restored and playback paused even if a step fails.
        """
        lock = self._pulse_lock()
        if not lock.acquire(blocking=False):
            return SpotifyResult.failure("Another Spotify sync is in progress", skipped=True)
        try:
            return self._pulse(title, artist, position_seconds, pulse_seconds)
        except Exception as exc:
            return SpotifyResult.failure(_reason(exc, "Spotify sync failed"))
        finally:
            lock.release()

    def _pulse(self, title, artist, position_seconds, pulse_seconds):
        track = self.find_track(title, artist)
        if not track or not track.get("uri"):
            return SpotifyResult.failure("Spotify could not find a confident track match",
                                         skipped=True)
        devices = []
        device = self.preferred_device(computer_only=True, devices_out=devices)
        if not device or not device.get("id"):
            return SpotifyResult.failure("Open Spotify on this Mac before enabling Spotify Sync",
                                         skipped=True)
        original_volume = device.get("volume_percent")
        if isinstance(original_volume, bool) or not isinstance(original_volume, int):
            # Without a known volume we could not restore it, so never mute.
            return SpotifyResult.failure("Spotify on this Mac does not report its volume",
                                         skipped=True)
        conflict = self._user_playback_conflict(device, devices, track["uri"])
        if conflict:
            return SpotifyResult.failure(conflict, skipped=True)

        device_query = urllib.parse.urlencode({"device_id": device["id"]})
        duration_ms = track.get("duration_ms")
        position_ms = clamp_position_ms(position_seconds, duration_ms)
        try:
            pulse = max(.20, min(.75, float(pulse_seconds)))
        except (TypeError, ValueError):
            pulse = .35
        mute_attempted = play_attempted = False
        try:
            mute_attempted = True
            self._api("PUT", f"/me/player/volume?volume_percent=0&{device_query}")
            # Mute first so the catalog copy is never mixed into VYNL playback.
            time.sleep(.10)
            play_attempted = True
            self._api("PUT", f"/me/player/play?{device_query}",
                      {"uris": [track["uri"]], "position_ms": position_ms})
            time.sleep(pulse)
        finally:
            # Never leave Spotify playing or muted, whatever failed above.
            if play_attempted:
                self._retry_quietly("PUT", f"/me/player/pause?{device_query}")
            if mute_attempted:
                time.sleep(.05)
                restore = max(0, min(100, original_volume))
                self._retry_quietly(
                    "PUT", f"/me/player/volume?volume_percent={restore}&{device_query}")
        return SpotifyResult(True, "Spotify activity synced",
                             device=device.get("name") or "Spotify on this Mac",
                             duration_ms=duration_ms, track_uri=track["uri"])

    def _retry_quietly(self, method, path, attempts=2):
        for _ in range(attempts):
            try:
                self._api(method, path)
                return True
            except Exception:
                continue
        return False

    def pulse_match(self, title, artist, position_seconds=0.0, pulse_seconds=0.35):
        """Legacy name for ``sync_match``. Returns a SpotifyResult; unpacking a
        failed result as ``device, duration_ms`` raises SpotifyError."""
        return self.sync_match(title, artist, position_seconds, pulse_seconds)


def _reason(exc, fallback):
    if isinstance(exc, SpotifyError) and str(exc):
        return str(exc)
    return fallback
